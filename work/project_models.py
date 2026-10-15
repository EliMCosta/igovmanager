"""Project planning and management records."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext, gettext_lazy

from core.fields import MoneyField
from core.models import TimeStampedUUIDModel
from work.models import TaskKind, TaskStructure, WorkPriority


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
    lessons_learned = models.TextField(gettext_lazy("Lessons learned"), blank=True)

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
        if (
            self.delivery.project_id != self.project_id
            or self.delivery.structure_type != TaskStructure.PACKAGE
        ):
            raise ValidationError(gettext("Select a delivery or a work package from this project."))

    def __str__(self):
        from core.localization import format_money

        return f"{self.description} · {format_money(self.estimated)}"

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
    title = models.CharField(gettext_lazy("Title"), max_length=220)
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
            raise ValidationError(gettext("Enter the item and the new cost together."))
        if not (self.proposed_scope.strip() or self.planned_start or self.planned_end or self.cost_id):
            raise ValidationError(gettext("Enter at least one specific change."))
        effective_start = self.planned_start or (self.project.planned_start if self.project_id else None)
        effective_end = self.planned_end or (self.project.planned_end if self.project_id else None)
        if effective_start and effective_end and effective_end < effective_start:
            raise ValidationError(gettext("The planned end cannot precede the beginning."))

    class Meta:
        verbose_name = gettext_lazy("Project change")
        verbose_name_plural = gettext_lazy("Project changes")


class TaskFieldType(models.TextChoices):
    TEXT = "TEXT", gettext_lazy("Text")
    NUMBER = "NUMBER", gettext_lazy("Number")
    DATE = "DATE", gettext_lazy("Date")
    CHOICE = "CHOICE", gettext_lazy("Choice")
    LABELS = "LABELS", gettext_lazy("Labels")


class TaskTemplate(TimeStampedUUIDModel):
    """A task type: its own custom fields plus the defaults a task created from it starts with."""

    name = models.CharField(gettext_lazy("Name"), max_length=120, unique=True)
    description = models.TextField(
        gettext_lazy("When to use"), blank=True, help_text=gettext_lazy("Shown when choosing the template.")
    )
    active = models.BooleanField(
        gettext_lazy("Active"),
        default=True,
        help_text=gettext_lazy(
            "Inactive templates are no longer offered; routines and flow steps that use one keep it."
        ),
    )
    task_description = models.TextField(gettext_lazy("Task description"), blank=True)
    acceptance_criteria = models.TextField(gettext_lazy("Acceptance criteria"), blank=True)
    kind = models.CharField(
        gettext_lazy("Kind"), max_length=12, choices=TaskKind.choices, default=TaskKind.EXECUTE
    )
    priority = models.CharField(
        gettext_lazy("Priority"), max_length=12, choices=WorkPriority.choices, default=WorkPriority.NORMAL
    )
    estimated_hours = models.DecimalField(
        gettext_lazy("Estimated effort (hours)"),
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    checklist = models.TextField(
        gettext_lazy("Checklist"), blank=True, help_text=gettext_lazy("One checklist item per line.")
    )

    class Meta:
        verbose_name = gettext_lazy("Task template")
        verbose_name_plural = gettext_lazy("Task templates")
        ordering = ["name", "pk"]

    @property
    def checklist_items(self):
        return [line.strip()[:240] for line in self.checklist.splitlines() if line.strip()]

    def task_defaults(self):
        """What a task created from the template starts with where its creator gives nothing."""
        return {
            "description": self.task_description,
            "acceptance_criteria": self.acceptance_criteria,
            "kind": self.kind,
            "priority": self.priority,
            "estimated_hours": self.estimated_hours,
        }

    def __str__(self):
        return self.name


class TaskFieldDefinition(TimeStampedUUIDModel):
    """A task field of a project or of a task template; values live in Task.custom_values under ``key``."""

    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_fields",
        verbose_name=gettext_lazy("Project"),
    )
    template = models.ForeignKey(
        TaskTemplate,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_fields",
        verbose_name=gettext_lazy("Task template"),
    )
    key = models.SlugField(
        gettext_lazy("Key"),
        max_length=40,
        help_text=gettext_lazy(
            "Lowercase identifier used in the API and in queries (cf.key); cannot change."
        ),
    )
    label = models.CharField(gettext_lazy("Label"), max_length=120)
    field_type = models.CharField(
        gettext_lazy("Type"), max_length=8, choices=TaskFieldType.choices, default=TaskFieldType.TEXT
    )
    options = models.TextField(
        gettext_lazy("Options"), blank=True, help_text=gettext_lazy("Choice fields: one option per line.")
    )
    required = models.BooleanField(gettext_lazy("Required"), default=False)
    active = models.BooleanField(
        gettext_lazy("Active"), default=True, help_text=gettext_lazy("Inactive fields keep stored values.")
    )

    class Meta:
        verbose_name = gettext_lazy("Custom task field")
        verbose_name_plural = gettext_lazy("Custom task fields")
        ordering = ["label", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["project", "key"], name="work_task_field_key"),
            models.UniqueConstraint(fields=["template", "key"], name="work_task_template_field_key"),
            models.CheckConstraint(
                condition=models.Q(project__isnull=True) ^ models.Q(template__isnull=True),
                name="work_task_field_one_owner",
            ),
        ]

    @property
    def option_list(self):
        return [line.strip() for line in self.options.splitlines() if line.strip()]

    def clean(self):
        import re

        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.key or ""):
            raise ValidationError({"key": gettext("Use lowercase letters, digits and underscores.")})
        if self.pk:
            stored = TaskFieldDefinition.objects.filter(pk=self.pk).values_list("key", "field_type").first()
            if stored and stored != (self.key, self.field_type):
                raise ValidationError(
                    gettext("The key and type of a field cannot change; create another field.")
                )
        if self.field_type == TaskFieldType.CHOICE and not self.option_list:
            raise ValidationError({"options": gettext("Choice fields need at least one option.")})
        owner = self.project if self.project_id else self.template if self.template_id else None
        # A project field and a template field with one key would share one value of a task.
        other_side = (
            models.Q(template__tasks__project_id=self.project_id)
            if self.project_id
            else models.Q(project__tasks__template_id=self.template_id)
        )
        if owner is not None and (
            TaskFieldDefinition.objects.filter(other_side, key=self.key).exclude(pk=self.pk).exists()
        ):
            raise ValidationError(
                {"key": gettext("Tasks here already use this key from their project or task template.")}
            )
        if self.field_type == TaskFieldType.CHOICE and owner is not None:
            from django.db.models.fields.json import KeyTextTransform
            from django.db.models.functions import Cast

            def removed_in_use(rows):
                rows = rows.annotate(
                    _field_value=Cast(KeyTextTransform(self.key, "custom_values"), models.TextField())
                )
                return (
                    rows.filter(_field_value__isnull=False)
                    .exclude(_field_value__in=self.option_list)
                    .exists()
                )

            # Tasks hold values; routines and flow steps preset them for the tasks they generate.
            holders = [owner.tasks, *([owner.routines, owner.flow_steps] if self.template_id else [])]
            if any(removed_in_use(rows) for rows in holders):
                raise ValidationError(
                    {
                        "options": gettext(
                            "Options already in use cannot be removed; deactivate the field instead."
                        )
                    }
                )

    def __str__(self):
        return self.label


class SavedTaskFilter(TimeStampedUUIDModel):
    """A named task query (work.task_query) kept by its owner."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="saved_task_filters",
        verbose_name=gettext_lazy("Owner"),
    )
    name = models.CharField(gettext_lazy("Name"), max_length=120)
    query = models.TextField(gettext_lazy("Query"), max_length=1000)

    class Meta:
        verbose_name = gettext_lazy("Saved task filter")
        verbose_name_plural = gettext_lazy("Saved task filters")
        ordering = ["name", "pk"]
        constraints = [models.UniqueConstraint(fields=["owner", "name"], name="work_saved_filter_name")]

    def clean(self):
        from .task_query import compile_query

        compile_query(self.query, self.owner)

    def __str__(self):
        return self.name
