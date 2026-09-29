"""Project planning and management records."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.models import TimeStampedUUIDModel


class CalendarException(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="calendar_exceptions",
        verbose_name=gettext_lazy("Project"),
    )
    date = models.DateField(gettext_lazy("Date"))
    working = models.BooleanField(gettext_lazy("Working day"), default=False)
    label = models.CharField(gettext_lazy("Description"), max_length=160)

    class Meta:
        verbose_name = gettext_lazy("Calendar exception")
        verbose_name_plural = gettext_lazy("Calendar exceptions")
        ordering = ["date"]
        constraints = [models.UniqueConstraint(fields=["project", "date"], name="work_calendar_date_unique")]


class TaskDependency(TimeStampedUUIDModel):
    class Type(models.TextChoices):
        FS = "FS", gettext_lazy("Finish → start")
        SS = "SS", gettext_lazy("Start → start")
        FF = "FF", gettext_lazy("Finish → finish")
        SF = "SF", gettext_lazy("Start → finish")

    dependency_type = models.CharField(
        gettext_lazy("Type"), max_length=2, choices=Type.choices, default=Type.FS
    )

    predecessor = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="outgoing_dependencies",
        verbose_name=gettext_lazy("Predecessor"),
    )
    successor = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="incoming_dependencies",
        verbose_name=gettext_lazy("Successor"),
    )
    lag = models.IntegerField(
        gettext_lazy("Lead / lag (working days)"),
        default=0,
        validators=[MinValueValidator(-3650), MaxValueValidator(3650)],
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Task dependency")
        verbose_name_plural = gettext_lazy("Task dependencies")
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
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="schedule_baselines",
        verbose_name=gettext_lazy("Project"),
    )
    title = models.CharField(gettext_lazy("Title"), max_length=160)
    justification = models.TextField(gettext_lazy("Reason"))
    snapshot = models.JSONField(verbose_name=gettext_lazy("Snapshot"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Schedule baseline")
        verbose_name_plural = gettext_lazy("Schedule baselines")
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Baselines are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Baselines are immutable."))


def validate_owner(project, owner_id):
    if not project.memberships.filter(user_id=owner_id, user__is_active=True).exists():
        raise ValidationError(gettext("The person responsible shall be an active member of the project."))


class ProjectCharter(TimeStampedUUIDModel):
    project = models.OneToOneField(
        "work.Project", on_delete=models.PROTECT, related_name="charter", verbose_name=gettext_lazy("Project")
    )
    justification = models.TextField(gettext_lazy("Reason"))
    scope = models.TextField(gettext_lazy("Scope"))
    sponsor = models.CharField(gettext_lazy("Sponsor"), max_length=220)
    success_criteria = models.TextField(gettext_lazy("Success criteria"))
    acceptance = models.TextField(gettext_lazy("Accepted closure"), blank=True)
    lessons_learned = models.TextField(gettext_lazy("Lessons Learned"), blank=True)

    class Meta:
        verbose_name = gettext_lazy("Project charter")
        verbose_name_plural = gettext_lazy("Project charters")


class ProjectStakeholder(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="stakeholders",
        verbose_name=gettext_lazy("Project"),
    )
    name = models.CharField(gettext_lazy("Name"), max_length=220)
    role = models.CharField(gettext_lazy("Participation"), max_length=220)
    expectations = models.TextField(gettext_lazy("Expectations"))

    class Meta:
        verbose_name = gettext_lazy("Project stakeholder")
        verbose_name_plural = gettext_lazy("Project stakeholders")


class ProjectCost(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, related_name="costs", verbose_name=gettext_lazy("Project")
    )
    delivery = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, related_name="costs", verbose_name=gettext_lazy("Deliverable")
    )
    description = models.CharField(gettext_lazy("Description"), max_length=220)
    estimated = MoneyField(
        gettext_lazy("Estimated"), max_digits=22, decimal_places=4, validators=[MinValueValidator(0)]
    )
    actual = MoneyField(
        gettext_lazy("Actual"),
        max_digits=22,
        decimal_places=4,
        default=0,
        validators=[MinValueValidator(0)],
    )

    def clean(self):
        if self.delivery.project_id != self.project_id or self.delivery.structure_type != "PACKAGE":
            raise ValidationError(gettext("Select a delivery or a work package from this project."))

    class Meta:
        verbose_name = gettext_lazy("Project cost")
        verbose_name_plural = gettext_lazy("Project costs")


class ProjectRiskStatus(models.TextChoices):
    OPEN = "OPEN", gettext_lazy("Open")
    MITIGATING = "MITIGATING", gettext_lazy("Response under way")
    OCCURRED = "OCCURRED", gettext_lazy("Occurred")
    CLOSED = "CLOSED", gettext_lazy("Closed")


RISK_SCALE = [MinValueValidator(1), MaxValueValidator(5)]


class ProjectRisk(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="project_risks",
        verbose_name=gettext_lazy("Project"),
    )
    title = models.CharField(gettext_lazy("Risk"), max_length=220)
    # The same 1–5 probability × impact scale as governance risks.
    probability = models.PositiveSmallIntegerField(
        gettext_lazy("Probability (1–5)"), default=3, validators=RISK_SCALE
    )
    impact = models.PositiveSmallIntegerField(gettext_lazy("Impact (1–5)"), default=3, validators=RISK_SCALE)
    risk_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_project_risks",
        verbose_name=gettext_lazy("Risk owner"),
        help_text=gettext_lazy("Empty means the project manager."),
    )
    status = models.CharField(
        gettext_lazy("Status"),
        max_length=12,
        choices=ProjectRiskStatus.choices,
        default=ProjectRiskStatus.OPEN,
    )
    assessment = models.TextField(gettext_lazy("Probability and impact assessment"), blank=True)
    response = models.TextField(gettext_lazy("Response"))
    institutional_risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Organizational risk"),
    )

    @property
    def owner(self):
        return self.risk_owner if self.risk_owner_id else self.project.manager

    @property
    def owner_id(self):
        return self.risk_owner_id or self.project.manager_id

    @property
    def exposure(self) -> int:
        return self.probability * self.impact

    def clean(self) -> None:
        if self.risk_owner_id and self.project_id:
            validate_owner(self.project, self.risk_owner_id)

    class Meta:
        verbose_name = gettext_lazy("Project risk")
        verbose_name_plural = gettext_lazy("Project risks")


class ProjectChange(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="change_requests",
        verbose_name=gettext_lazy("Project"),
    )
    title = models.CharField(gettext_lazy("Request"), max_length=220)
    justification = models.TextField(gettext_lazy("Reason"))
    scope_impact = models.TextField(gettext_lazy("Impact on scope"))
    schedule_impact = models.TextField(gettext_lazy("Impact on time"))
    cost_impact = models.TextField(gettext_lazy("Cost impact"))
    proposed_scope = models.TextField(gettext_lazy("New scope"), blank=True)
    planned_start = models.DateField(gettext_lazy("New start of project"), null=True, blank=True)
    planned_end = models.DateField(gettext_lazy("New project ending"), null=True, blank=True)
    cost = models.ForeignKey(
        ProjectCost, on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Cost item")
    )
    proposed_estimated = MoneyField(
        gettext_lazy("New estimated cost"),
        max_digits=22,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    state = models.CharField(
        max_length=12,
        choices=[
            ("PENDING", gettext_lazy("Pending")),
            ("APPROVED", gettext_lazy("Approved")),
            ("REJECTED", gettext_lazy("Rejected")),
        ],
        default="PENDING",
        verbose_name=gettext_lazy("Status"),
    )
    decision_note = models.TextField(blank=True, verbose_name=gettext_lazy("Decision note"))
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="project_change_decisions",
        verbose_name=gettext_lazy("Decided by"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Decided at"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="project_change_requests",
        verbose_name=gettext_lazy("Created by"),
    )

    def clean(self):
        if self.cost_id and self.cost.project_id != self.project_id:
            raise ValidationError(gettext("The cost item must belong to the project."))
        if bool(self.cost_id) != (self.proposed_estimated is not None):
            raise ValidationError(gettext("Inform the item and the new cost together."))
        if not (self.proposed_scope.strip() or self.planned_start or self.planned_end or self.cost_id):
            raise ValidationError(gettext("Please inform at least one specific change."))
        effective_start = self.planned_start or (self.project.planned_start if self.project_id else None)
        effective_end = self.planned_end or (self.project.planned_end if self.project_id else None)
        if effective_start and effective_end and effective_end < effective_start:
            raise ValidationError(gettext("The planned end cannot precede the beginning."))

    class Meta:
        verbose_name = gettext_lazy("Project change")
        verbose_name_plural = gettext_lazy("Project changes")
