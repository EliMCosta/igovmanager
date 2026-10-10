"""Management portfolios, programs and their executive records."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.models import TimeStampedUUIDModel
from governance.models.planning import ICTPlanKind

STATUSES = [
    (v, label)
    for v, label in (
        ("PLANNED", pgettext_lazy("project status", "Planned")),
        ("ACTIVE", pgettext_lazy("project status", "Active")),
        ("PAUSED", pgettext_lazy("project status", "Paused")),
        ("COMPLETED", pgettext_lazy("project status", "Completed")),
        ("CANCELLED", pgettext_lazy("project status", "Cancelled")),
    )
]


class ManagementGroup(TimeStampedUUIDModel):
    code = models.CharField(gettext_lazy("Code"), max_length=40, unique=True)
    title = models.CharField(gettext_lazy("Name"), max_length=220)
    description = models.TextField(gettext_lazy("Description"))
    objective = models.TextField(gettext_lazy("Objective"))
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        verbose_name=gettext_lazy("Unit"),
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=gettext_lazy("Owner"),
        on_delete=models.PROTECT,
        related_name="managed_%(class)ss",
    )
    planned_start = models.DateField(gettext_lazy("Planned start"))
    planned_end = models.DateField(gettext_lazy("Planned termination"))
    status = models.CharField(gettext_lazy("Status"), max_length=12, choices=STATUSES, default="PLANNED")
    status_note = models.TextField(gettext_lazy("Status note"), blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_%(class)ss",
        verbose_name=gettext_lazy("Created by"),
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
            raise ValidationError(
                {"planned_end": gettext("The end must be later or equal to the beginning.")}
            )

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Close the record; the history must be preserved."))


class Program(ManagementGroup):
    class Meta(ManagementGroup.Meta):
        verbose_name = gettext_lazy("Program")
        verbose_name_plural = gettext_lazy("Programs")


class ManagementPortfolio(ManagementGroup):
    title = models.CharField(gettext_lazy("Name"), max_length=255)
    planning_plan = models.OneToOneField(
        "governance.ICTPlan",
        verbose_name=gettext_lazy("IT tactical plan"),
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_portfolio",
    )

    def clean(self):
        super().clean()
        if self.planning_plan_id and self.planning_plan.kind not in {
            ICTPlanKind.TACTICAL,
            ICTPlanKind.CONSOLIDATED,
        }:
            raise ValidationError(
                {
                    "planning_plan": gettext(
                        "Associate a tactical IT plan or consolidated strategic/tactical IT plan."
                    )
                }
            )

    class Meta(ManagementGroup.Meta):
        verbose_name = gettext_lazy("Management portfolio")
        verbose_name_plural = gettext_lazy("Management portfolios")


class ManagementMembership(TimeStampedUUIDModel):
    portfolio = models.ForeignKey(
        ManagementPortfolio,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="memberships",
        verbose_name=gettext_lazy("Portfolio"),
    )
    program = models.ForeignKey(
        Program,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="memberships",
        verbose_name=gettext_lazy("Program"),
    )
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_memberships",
        verbose_name=gettext_lazy("Project"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Management membership")
        verbose_name_plural = gettext_lazy("Management memberships")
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
        gettext_lazy("Relationship"),
        max_length=10,
        choices=[("RELATED", gettext_lazy("Related to")), ("DEPENDS", gettext_lazy("Depends on"))],
    )
    source_project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_out",
        verbose_name=gettext_lazy("Source project"),
    )
    source_program = models.ForeignKey(
        Program,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_out",
        verbose_name=gettext_lazy("Source program"),
    )
    target_project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_in",
        verbose_name=gettext_lazy("Target project"),
    )
    target_program = models.ForeignKey(
        Program,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_in",
        verbose_name=gettext_lazy("Target program"),
    )
    justification = models.TextField(gettext_lazy("Reason"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Management relation")
        verbose_name_plural = gettext_lazy("Management relations")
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
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="executive_reports",
        verbose_name=gettext_lazy("Project"),
    )
    program = models.ForeignKey(
        Program,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="executive_reports",
        verbose_name=gettext_lazy("Program"),
    )
    portfolio = models.ForeignKey(
        ManagementPortfolio,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="executive_reports",
        verbose_name=gettext_lazy("Portfolio"),
    )
    comment = models.TextField(gettext_lazy("Comment"))
    health = models.CharField(
        gettext_lazy("Assessment of the manager"),
        max_length=12,
        choices=[
            ("ON_TRACK", gettext_lazy("On track")),
            ("ATTENTION", gettext_lazy("Warning")),
            ("CRITICAL", gettext_lazy("Critical")),
        ],
    )
    next_steps = models.TextField(gettext_lazy("Next steps"), blank=True)
    metrics_snapshot = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Metrics when reported")
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Executive report")
        verbose_name_plural = gettext_lazy("Executive reports")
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
            raise ValidationError(gettext("Post a new report to correct the previous one."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Reports are historical and cannot be deleted."))
