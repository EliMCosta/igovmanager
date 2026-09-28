"""Project planning, measurable outcomes and management records."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.models import TimeStampedUUIDModel
from governance import performance
from governance.models import KeyResultAmbition, MeasurementState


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


class OKRCycle(TimeStampedUUIDModel):
    class State(models.TextChoices):
        DRAFT = "DRAFT", gettext_lazy("Draft")
        ACTIVE = "ACTIVE", gettext_lazy("Active")
        CLOSED = "CLOSED", gettext_lazy("Closed")

    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="okr_cycles",
        verbose_name=gettext_lazy("Project"),
    )
    title = models.CharField(gettext_lazy("Cycle"), max_length=160)
    start_date = models.DateField(gettext_lazy("Start"))
    end_date = models.DateField(gettext_lazy("End"))
    state = models.CharField(
        max_length=10, choices=State.choices, default=State.DRAFT, verbose_name=gettext_lazy("Status")
    )
    final_assessment = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Final assessment")
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Okr cycle")
        verbose_name_plural = gettext_lazy("Okr cycles")
        ordering = ["-start_date", "title"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")), name="work_okr_cycle_dates"
            )
        ]

    def __str__(self):
        return self.title

    def clean(self):
        if not self.project.okr_enabled:
            raise ValidationError(gettext("Enable OKRs in project settings to edit these records."))
        if (
            self.start_date
            and self.end_date
            and not (
                self.project.planned_start <= self.start_date <= self.end_date <= self.project.planned_end
            )
        ):
            raise ValidationError(gettext("The cycle should be within the project period."))


class OKRObjective(TimeStampedUUIDModel):
    cycle = models.ForeignKey(
        OKRCycle, on_delete=models.PROTECT, related_name="objectives", verbose_name=gettext_lazy("Cycle")
    )
    title = models.CharField(gettext_lazy("Objective"), max_length=220)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Owner")
    )
    original = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="copies",
        verbose_name=gettext_lazy("Original"),
    )

    def __str__(self):
        return self.title

    def clean(self):
        validate_owner(self.cycle.project, self.owner_id)

    def summary_for(self, user):
        values = [result.progress_for(user) for result in self.key_results.all()]
        return {
            "progress": round(sum(value or 0 for value in values) / len(values), 2) if values else None,
            "coverage": round(sum(value is not None for value in values) * 100 / len(values))
            if values
            else 0,
        }

    @property
    def progress(self):
        values = [result.progress for result in self.key_results.all()]
        return round(sum(value or 0 for value in values) / len(values), 2) if values else None

    @property
    def measurement_coverage(self):
        results = list(self.key_results.all())
        return round(sum(r.progress is not None for r in results) * 100 / len(results)) if results else 0

    class Meta:
        verbose_name = gettext_lazy("Okr objective")
        verbose_name_plural = gettext_lazy("Okr objectives")


def validate_owner(project, owner_id):
    if not project.memberships.filter(user_id=owner_id, user__is_active=True).exists():
        raise ValidationError(gettext("The person responsible shall be an active member of the project."))


class KeyResult(TimeStampedUUIDModel):
    class Direction(models.TextChoices):
        INCREASE = "INCREASE", gettext_lazy("Increase")
        DECREASE = "DECREASE", gettext_lazy("Decrease")

    objective = models.ForeignKey(
        OKRObjective,
        on_delete=models.PROTECT,
        related_name="key_results",
        verbose_name=gettext_lazy("Objective"),
    )
    title = models.CharField(gettext_lazy("Key result"), max_length=220)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Owner")
    )
    unit_of_measure = models.ForeignKey(
        "governance.ReferenceValue",
        on_delete=models.PROTECT,
        verbose_name=gettext_lazy("Unit of measurement"),
        limit_choices_to={"kind": "INDICATOR_UNIT"},
    )
    initial_value = models.DecimalField(gettext_lazy("Initial value"), max_digits=20, decimal_places=4)
    target_value = models.DecimalField(gettext_lazy("Target"), max_digits=20, decimal_places=4)
    direction = models.CharField(gettext_lazy("Direction"), max_length=10, choices=Direction.choices)
    due_date = models.DateField(gettext_lazy("Time limit"))
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Reference indicator"),
    )
    ambition = models.CharField(
        max_length=12,
        choices=KeyResultAmbition.choices,
        default=KeyResultAmbition.COMMITTED,
        verbose_name=gettext_lazy("Ambition"),
        help_text=gettext_lazy(
            "Committed key results are expected in full; aspirational ones succeed at 70%."
        ),
    )

    def __str__(self):
        return self.title

    def clean(self):
        cycle = self.objective.cycle
        validate_owner(cycle.project, self.owner_id)
        if self.initial_value is not None and self.target_value is not None:
            difference = self.target_value - self.initial_value
            if difference == 0 or (difference > 0) != (self.direction == self.Direction.INCREASE):
                raise ValidationError(
                    gettext("The target must differ from the initial value in the chosen direction.")
                )
        if self.due_date and not cycle.start_date <= self.due_date <= cycle.end_date:
            raise ValidationError(gettext("The deadline should be within the cycle."))
        if self.indicator_id:
            expected = {"AT_LEAST": self.Direction.INCREASE, "AT_MOST": self.Direction.DECREASE}
            if self.unit_of_measure_id != self.indicator.unit_of_measure_id or (
                self.indicator.direction in expected and self.direction != expected[self.indicator.direction]
            ):
                raise ValidationError(
                    gettext("Use the unit of measurement and direction of the reference indicator.")
                )

    def latest_value_for(self, user=None):
        if self.indicator_id:
            from governance.services.planning import visible_indicator_measurements

            cycle = self.objective.cycle
            measurements = self.indicator.measurements.filter(
                state=MeasurementState.APPROVED,
                period_end__gte=cycle.start_date,
                period_end__lte=min(timezone.localdate(), cycle.end_date),
            ).filter(Q(source_monitoring_period__isnull=True) | Q(source_monitoring_period__state="APPROVED"))
            if user is not None:
                measurements = visible_indicator_measurements(measurements, user)
            measurement = measurements.order_by("-period_end", "-approved_at", "-pk").first()
            return measurement.actual_value if measurement else None
        checkin = self.latest_checkin
        return checkin.value if checkin else None

    @property
    def latest_value(self):
        return self.latest_value_for()

    @property
    def latest_checkin(self):
        cached = getattr(self, "_prefetched_objects_cache", {}).get("checkins")
        if cached is not None:
            return max(cached, key=lambda row: (row.date, row.created_at, str(row.pk)), default=None)
        return self.checkins.order_by("-date", "-created_at", "-pk").first()

    def progress_for(self, user=None):
        return performance.progress(
            self.initial_value,
            self.target_value,
            self.latest_value_for(user),
            direction=self.performance_direction,
        )

    @property
    def performance_direction(self):
        if self.indicator_id:
            return self.indicator.direction
        return "AT_LEAST" if self.direction == self.Direction.INCREASE else "AT_MOST"

    @property
    def progress(self):
        return self.progress_for()

    def summary_for(self, user=None):
        cycle = self.objective.cycle
        return performance.key_result(
            direction=self.performance_direction,
            baseline=self.initial_value,
            target=self.target_value,
            value=self.latest_value_for(user),
            ambition=self.ambition,
            start=cycle.start_date,
            end=self.due_date,
            today=timezone.localdate(),
        )

    @property
    def summary(self):
        return self.summary_for()

    class Meta:
        verbose_name = gettext_lazy("Key result")
        verbose_name_plural = gettext_lazy("Key results")


class OKRCheckIn(TimeStampedUUIDModel):
    key_result = models.ForeignKey(
        KeyResult, on_delete=models.PROTECT, related_name="checkins", verbose_name=gettext_lazy("Key result")
    )
    date = models.DateField(gettext_lazy("Date"), default=timezone.localdate)
    value = models.DecimalField(gettext_lazy("Observed value"), max_digits=20, decimal_places=4)
    comment = models.TextField(gettext_lazy("Comment"))
    confidence = models.CharField(
        gettext_lazy("Confidence"),
        max_length=10,
        choices=list(performance.PACE_LABELS.items()),
        blank=True,
        help_text=gettext_lazy("How likely the target is to be reached by its deadline."),
    )
    evidence_reference = models.CharField(gettext_lazy("Evidence reference"), max_length=500, blank=True)
    attachment = models.ForeignKey(
        "work.TaskAttachment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Attachment of the task"),
    )
    corrects = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="correction",
        verbose_name=gettext_lazy("Correct record"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Okr check in")
        verbose_name_plural = gettext_lazy("Okr check ins")
        ordering = ["-date", "-created_at"]

    def clean(self):
        if self.key_result.indicator_id:
            raise ValidationError(
                gettext("This key result is measured by the approved measurements of its indicator.")
            )
        cycle = self.key_result.objective.cycle
        if cycle.state != OKRCycle.State.ACTIVE:
            raise ValidationError(gettext("Check-ins require active cycle."))
        if not cycle.start_date <= self.date <= min(timezone.localdate(), cycle.end_date):
            raise ValidationError(gettext("The date must belong to the cycle and cannot be future."))
        if not (self.evidence_reference.strip() or self.attachment_id):
            raise ValidationError(gettext("Report a reference or attachment as evidence."))
        if self.attachment_id and (
            not self.attachment.available or self.attachment.task.project_id != cycle.project_id
        ):
            raise ValidationError(gettext("The annex shall be available and be part of the project."))
        if self.corrects_id and (
            self.corrects.key_result_id != self.key_result_id or self.corrects.date != self.date
        ):
            raise ValidationError(
                gettext("The correction must have the same key result and date as the original record.")
            )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Register a fix; check-ins are immutable."))
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Check-ins are immutable."))


class KRContribution(TimeStampedUUIDModel):
    key_result = models.ForeignKey(
        KeyResult,
        on_delete=models.PROTECT,
        related_name="contributions",
        verbose_name=gettext_lazy("Key result"),
    )
    task = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="okr_contributions",
        verbose_name=gettext_lazy("Task or delivery"),
    )

    class Meta:
        verbose_name = gettext_lazy("Kr contribution")
        verbose_name_plural = gettext_lazy("Kr contributions")
        constraints = [
            models.UniqueConstraint(fields=["key_result", "task"], name="work_kr_contribution_unique")
        ]

    def clean(self):
        if self.task.project_id != self.key_result.objective.cycle.project_id:
            raise ValidationError(gettext("The contribution must belong to the same project."))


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
