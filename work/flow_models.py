"""Configurable step flows: templates, runs and the institutional calendar."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from core.models import TimeStampedUUIDModel


class CalendarDay(TimeStampedUUIDModel):
    """Institutional calendar exception applied to every flow (project calendars stay separate)."""

    date = models.DateField(gettext_lazy("Date"), unique=True)
    working = models.BooleanField(gettext_lazy("Working day"), default=False)
    label = models.CharField(gettext_lazy("Description"), max_length=160)

    class Meta:
        verbose_name = gettext_lazy("Institutional calendar day")
        verbose_name_plural = gettext_lazy("Institutional calendar")
        ordering = ["date"]

    def __str__(self):
        return f"{self.date:%Y-%m-%d} {self.label}"


class FlowTemplate(TimeStampedUUIDModel):
    flow_type = models.CharField(gettext_lazy("Flow type"), max_length=60)
    name = models.CharField(gettext_lazy("Name"), max_length=160)
    description = models.TextField(gettext_lazy("Description"), blank=True)
    safety_margin_days = models.PositiveIntegerField(
        gettext_lazy("Safety margin (working days)"),
        default=0,
        validators=[MaxValueValidator(3650)],
        help_text=gettext_lazy(
            "Slack below this margin marks a run at risk and anticipates the latest start."
        ),
    )
    is_default = models.BooleanField(gettext_lazy("Default for the flow type"), default=False)
    active = models.BooleanField(gettext_lazy("Active"), default=True)
    process = models.ForeignKey(
        "governance.ITProcess",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="flow_templates",
        verbose_name=gettext_lazy("Process"),
    )
    # Set by ``migrate_flow_templates``: the template is read-only and its steps are edited in this process.
    migrated_to = models.ForeignKey(
        "governance.ITProcess",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="migrated_flow_templates",
        verbose_name=gettext_lazy("Migrated to"),
    )

    class Meta:
        verbose_name = gettext_lazy("Flow template")
        verbose_name_plural = gettext_lazy("Flow templates")
        ordering = ["flow_type", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["flow_type"],
                condition=Q(is_default=True, active=True),
                name="work_flow_template_one_default",
            ),
            models.UniqueConstraint(fields=["flow_type", "name"], name="work_flow_template_name"),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        from .flow_types import get_flow_type

        if get_flow_type(self.flow_type) is None:
            raise ValidationError({"flow_type": gettext("Select a registered flow type.")})
        if self.is_default and not self.active:
            raise ValidationError({"is_default": gettext("An inactive template cannot be the default.")})

    @property
    def flow_type_label(self):
        from .flow_types import get_flow_type

        flow_type = get_flow_type(self.flow_type)
        return flow_type.label if flow_type else self.flow_type


class FlowTemplateStep(TimeStampedUUIDModel):
    template = models.ForeignKey(
        FlowTemplate, on_delete=models.CASCADE, related_name="steps", verbose_name=gettext_lazy("Template")
    )
    code = models.CharField(
        gettext_lazy("Code"),
        max_length=40,
        validators=[
            RegexValidator(r"^[A-Za-z0-9_.-]+$", gettext_lazy("Use letters, digits, dot, dash or _."))
        ],
        help_text=gettext_lazy("Stable identifier; keeps historical durations comparable."),
    )
    position = models.PositiveIntegerField(gettext_lazy("Order"))
    title = models.CharField(gettext_lazy("Title"), max_length=240)
    description = models.TextField(gettext_lazy("Description"), blank=True)
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Responsible unit"),
        help_text=gettext_lazy("Empty: the unit of the record the flow runs for."),
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Assignee"),
    )
    required_role = models.ForeignKey(
        "core.AccessRole",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Required role"),
    )
    required_capability = models.ForeignKey(
        "core.Capability",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Required capability"),
    )
    duration_days = models.PositiveIntegerField(
        gettext_lazy("Estimated duration (working days)"),
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(3650)],
    )
    predecessors = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="successors",
        verbose_name=gettext_lazy("Predecessors"),
    )
    task_template = models.ForeignKey(
        "work.TaskTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="flow_steps",
        verbose_name=gettext_lazy("Task template"),
        help_text=gettext_lazy("The step's task gets its fields and defaults; save to preset field values."),
    )
    # Values the step's task starts with; whoever carries it out fills in the rest.
    custom_values = models.JSONField(gettext_lazy("Custom field presets"), default=dict, blank=True)

    class Meta:
        verbose_name = gettext_lazy("Flow step")
        verbose_name_plural = gettext_lazy("Flow steps")
        ordering = ["template", "position"]
        constraints = [
            models.UniqueConstraint(fields=["template", "code"], name="work_flow_step_code"),
            models.UniqueConstraint(fields=["template", "position"], name="work_flow_step_position"),
            models.CheckConstraint(condition=Q(duration_days__gte=1), name="work_flow_step_duration"),
        ]

    def __str__(self):
        return f"{self.position}. {self.title}"

    def clean_fields(self, exclude=None):
        from .custom_fields import clean_presets

        # Normalized (dates to ISO text) before the JSON field validates them.
        self.custom_values = clean_presets(self.custom_values, self.task_template)
        super().clean_fields(exclude=exclude)

    def clean(self):
        targets = sum(
            bool(getattr(self, field))
            for field in ("assignee_id", "required_role_id", "required_capability_id")
        )
        if targets != 1:
            raise ValidationError(gettext("Select one assignee, role or capability."))
        if self.unit_id and not self.unit.active:
            raise ValidationError({"unit": gettext("Select an active unit.")})
        if self.required_role_id and not self.required_role.active:
            raise ValidationError({"required_role": gettext("The required role must be active.")})


class FlowRunState(models.TextChoices):
    RUNNING = "RUNNING", gettext_lazy("Running")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class ScheduleStatus(models.TextChoices):
    ON_TRACK = "ON_TRACK", gettext_lazy("On track")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    LATE = "LATE", gettext_lazy("Late")


class FlowRun(TimeStampedUUIDModel):
    template = models.ForeignKey(
        FlowTemplate, on_delete=models.PROTECT, related_name="runs", verbose_name=gettext_lazy("Template")
    )
    flow_type = models.CharField(gettext_lazy("Flow type"), max_length=60)
    subject_id = models.CharField(gettext_lazy("Record"), max_length=80)
    subject_label = models.CharField(gettext_lazy("Record"), max_length=240)
    unit = models.ForeignKey(
        "core.OrganizationUnit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Unit"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_flow_runs",
        verbose_name=gettext_lazy("Owner"),
    )
    started_on = models.DateField(gettext_lazy("Started on"))
    target_date = models.DateField(gettext_lazy("Target date"), null=True, blank=True)
    safety_margin_days = models.PositiveIntegerField(gettext_lazy("Safety margin (working days)"), default=0)
    state = models.CharField(
        gettext_lazy("Status"), max_length=12, choices=FlowRunState.choices, default=FlowRunState.RUNNING
    )
    completed_on = models.DateField(gettext_lazy("Completed on"), null=True, blank=True)
    baseline_end = models.DateField(gettext_lazy("Planned end"), null=True, blank=True)
    projected_end = models.DateField(gettext_lazy("Projected end"), null=True, blank=True)
    schedule_status = models.CharField(
        gettext_lazy("Schedule"),
        max_length=12,
        choices=ScheduleStatus.choices,
        default=ScheduleStatus.ON_TRACK,
    )
    projected_on = models.DateField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True, editable=False)

    class Meta:
        verbose_name = gettext_lazy("Flow run")
        verbose_name_plural = gettext_lazy("Flow runs")
        ordering = ["-started_on", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["flow_type", "subject_id"],
                condition=Q(state="RUNNING"),
                name="work_flow_run_one_running",
            ),
            models.CheckConstraint(
                condition=Q(state="RUNNING", completed_on__isnull=True) | ~Q(state="RUNNING"),
                name="work_flow_run_open_not_completed",
            ),
        ]
        indexes = [
            models.Index(fields=["state", "schedule_status"], name="work_flow_run_status_idx"),
            models.Index(fields=["flow_type", "subject_id"], name="work_flow_run_subject_idx"),
            models.Index(fields=["state", "projected_on"], name="work_flow_run_projected_idx"),
        ]

    def __str__(self):
        return f"{self.template} · {self.subject_label}"

    @property
    def flow(self):
        from .flow_types import get_flow_type

        return get_flow_type(self.flow_type)


class FlowRunStep(TimeStampedUUIDModel):
    """Immutable copy of a template step, frozen when the run starts."""

    run = models.ForeignKey(FlowRun, on_delete=models.PROTECT, related_name="steps")
    code = models.CharField(gettext_lazy("Code"), max_length=40)
    position = models.PositiveIntegerField(gettext_lazy("Order"))
    title = models.CharField(gettext_lazy("Title"), max_length=240)
    duration_days = models.PositiveIntegerField(gettext_lazy("Estimated duration (working days)"))
    predecessor_codes = models.JSONField(default=list)
    task = models.OneToOneField(
        "work.Task", on_delete=models.PROTECT, related_name="flow_step", verbose_name=gettext_lazy("Task")
    )
    baseline_start = models.DateField(gettext_lazy("Planned start"))
    baseline_end = models.DateField(gettext_lazy("Planned end"))
    projected_start = models.DateField(gettext_lazy("Projected start"))
    projected_end = models.DateField(gettext_lazy("Projected end"))
    started_on = models.DateField(gettext_lazy("Started on"), null=True, blank=True, editable=False)

    class Meta:
        verbose_name = gettext_lazy("Flow run step")
        verbose_name_plural = gettext_lazy("Flow run steps")
        ordering = ["run", "position"]
        constraints = [models.UniqueConstraint(fields=["run", "code"], name="work_flow_run_step_code")]
