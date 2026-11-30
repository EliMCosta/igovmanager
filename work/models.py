from __future__ import annotations

import functools
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext_lazy

from core.holders import holder_field
from core.holders import register as register_held
from core.models import (
    AccessRole,
    Capability,
    OrganizationUnit,
    RoleAssignment,
    TimeStampedUUIDModel,
)

from .task_workflow import default_task_workflow, validate_task_workflow


class SchedulingMode(models.TextChoices):
    MANUAL = "MANUAL", gettext_lazy("Manual")
    AUTO = "AUTO", gettext_lazy("Automatic")


class WorkPriority(models.TextChoices):
    LOW = "LOW", gettext_lazy("Low")
    NORMAL = "NORMAL", gettext_lazy("Normal")
    HIGH = "HIGH", gettext_lazy("High")
    URGENT = "URGENT", gettext_lazy("Urgent")


class ProjectStatus(models.TextChoices):
    PLANNED = "PLANNED", pgettext_lazy("project status", "Planned")
    ACTIVE = "ACTIVE", pgettext_lazy("project status", "Active")
    PAUSED = "PAUSED", pgettext_lazy("project status", "Paused")
    COMPLETED = "COMPLETED", pgettext_lazy("project status", "Completed")
    CANCELLED = "CANCELLED", pgettext_lazy("project status", "Cancelled")


class ProjectApproach(models.TextChoices):
    TRADITIONAL = "TRADITIONAL", gettext_lazy("Traditional")
    SCRUM = "SCRUM", gettext_lazy("Agile")


class ProjectManagerRole(models.TextChoices):
    PROJECT_MANAGER = "PROJECT_MANAGER", gettext_lazy("Project manager")
    SCRUM_MASTER = "SCRUM_MASTER", gettext_lazy("Scrum master")
    TECHNICAL_LEAD = "TECHNICAL_LEAD", gettext_lazy("Technical leader")


class TaskStructure(models.TextChoices):
    PACKAGE = "PACKAGE", gettext_lazy("Delivery or work package")
    ACTIVITY = "ACTIVITY", gettext_lazy("Task")
    MILESTONE = "MILESTONE", gettext_lazy("Milestone")


class TaskStatus(models.TextChoices):
    TODO = "TODO", gettext_lazy("To do")
    IN_PROGRESS = "IN_PROGRESS", gettext_lazy("In progress")
    WAITING = "WAITING", gettext_lazy("Waiting")
    BLOCKED = "BLOCKED", gettext_lazy("Blocked")
    DONE = "DONE", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


# Open Kanban columns that accept a work-in-progress limit.
WIP_STATUSES = ("TODO", "IN_PROGRESS", "WAITING", "BLOCKED")


class TaskOrigin(models.TextChoices):
    RECURRING = "RECURRING", gettext_lazy("Recurring")
    MANUAL = "MANUAL", gettext_lazy("Manual")
    MODULE = "MODULE", gettext_lazy("Module")
    OPERATION = "OPERATION", gettext_lazy("Operation")


class TaskKind(models.TextChoices):
    EXECUTE = "EXECUTE", gettext_lazy("Execute")
    REVIEW = "REVIEW", gettext_lazy("Review")
    FOLLOW_UP = "FOLLOW_UP", gettext_lazy("Follow up")
    ALERT = "ALERT", gettext_lazy("Handle alert")


TERMINAL_TASK_STATUSES = {TaskStatus.DONE, TaskStatus.CANCELLED}
TERMINAL_PROJECT_STATUSES = {ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}

# Workflow lifecycle order, not the alphabetical order of TaskStatus.values.
_STATUS_RANK_ORDER = (
    TaskStatus.TODO,
    TaskStatus.IN_PROGRESS,
    TaskStatus.WAITING,
    TaskStatus.BLOCKED,
    TaskStatus.DONE,
    TaskStatus.CANCELLED,
)


def completion(status, percent) -> float:
    """A leaf's completed fraction: done is whole, otherwise its reported percent."""
    return 1.0 if status == TaskStatus.DONE else (percent or 0) / 100


def leaf_done_share(total, done, estimated=0, hours=0, done_estimated=0, done_hours=0):
    """Done leaves in leaf units (done counts may be fractional: partly complete leaves). Once any leaf has a positive estimate, leaves weigh their
    estimated hours (unestimated or zero-hour ones weigh the average estimate, so open work
    always counts); otherwise each leaf weighs one."""
    if not estimated or not hours:
        return done
    average = float(hours) / estimated
    done_weight = float(done_hours) + (done - done_estimated) * average
    return total * done_weight / (float(hours) + (total - estimated) * average)


def leaves_done_share(leaves):
    """leaf_done_share for (status, estimated_hours, percent_complete) triples of leaf tasks."""
    leaves = [(completion(status, percent), float(hours or 0)) for status, hours, percent in leaves]
    estimated = [(share, hours) for share, hours in leaves if hours]
    return leaf_done_share(
        len(leaves),
        sum(share for share, _ in leaves),
        len(estimated),
        sum(hours for _, hours in estimated),
        sum(share for share, _ in estimated),
        sum(share * hours for share, hours in estimated),
    )


def priority_rank():
    """URGENT..LOW as an ascending integer, for ordering/sorting by priority."""
    return models.Case(
        models.When(priority=WorkPriority.URGENT, then=models.Value(0)),
        models.When(priority=WorkPriority.HIGH, then=models.Value(1)),
        models.When(priority=WorkPriority.NORMAL, then=models.Value(2)),
        models.When(priority=WorkPriority.LOW, then=models.Value(3)),
        output_field=models.IntegerField(),
    )


def status_rank():
    """Task status as an ascending integer in workflow lifecycle order."""
    return models.Case(
        *(
            models.When(status=status, then=models.Value(rank))
            for rank, status in enumerate(_STATUS_RANK_ORDER)
        ),
        output_field=models.IntegerField(),
    )


# Allowed status transitions for Project/Program/ManagementPortfolio records. COMPLETED -> ACTIVE is
# a justified reopen (requires justification, audited as any other transition) rather than a normal
# forward move.
PROJECT_TRANSITIONS = {
    ProjectStatus.PLANNED: {ProjectStatus.ACTIVE, ProjectStatus.CANCELLED},
    ProjectStatus.ACTIVE: {ProjectStatus.PAUSED, ProjectStatus.COMPLETED, ProjectStatus.CANCELLED},
    ProjectStatus.PAUSED: {ProjectStatus.ACTIVE, ProjectStatus.CANCELLED},
    ProjectStatus.COMPLETED: {ProjectStatus.ACTIVE},
    ProjectStatus.CANCELLED: set(),
}


def _scope_assignments(user, unit_id):
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if unit_id:
        return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id))
    return assignments.filter(unit__isnull=True)


def _user_acts_in_scope(user, unit_id) -> bool:
    return bool(user and user.is_active and _scope_assignments(user, unit_id).exists())


@functools.cache
def _main_delivery_titles() -> frozenset[str]:
    # Stored in the language of whoever created the project; recognise every installed translation.
    from django.utils import translation

    titles = set()
    for code, _name in settings.LANGUAGES:
        with translation.override(code):
            titles.add(str(gettext_lazy("Main delivery")))
    return frozenset(titles)


def _create_main_delivery(project: Project) -> None:
    """Create the top-level delivery a traditional project needs, whether new or just switched from Scrum."""
    Task.objects.create(
        project=project,
        unit=project.unit,
        title=gettext_lazy("Main delivery"),
        structure_type="PACKAGE",
        assignee=project.manager,
        created_by=project.created_by,
        updated_by=project.updated_by,
        status="DONE"
        if project.status == "COMPLETED"
        else "CANCELLED"
        if project.status == "CANCELLED"
        else "TODO",
        closed_at=project.completed_at or timezone.now()
        if project.status in TERMINAL_PROJECT_STATUSES
        else None,
    )


class Project(TimeStampedUUIDModel):
    gantt_enabled = models.BooleanField(gettext_lazy("Enable Gantt view"), default=True)
    kanban_enabled = models.BooleanField(gettext_lazy("Enable Kanban view"), default=False)
    # Soft work-in-progress limits per open Kanban column, e.g. {"IN_PROGRESS": 5}.
    kanban_wip_limits = models.JSONField(gettext_lazy("Kanban WIP limits"), default=dict, blank=True)

    def __init__(self, *args, **kwargs):
        # Database hydration supplies positional field values. Only new, keyword
        # instances need defaults selected from their approach.
        if not args:
            from .project_configuration import approach_defaults

            for name, value in approach_defaults(kwargs.get("approach", "TRADITIONAL")).items():
                kwargs.setdefault(name, value)
        super().__init__(*args, **kwargs)

    @property
    def is_agile(self):
        return self.approach == ProjectApproach.SCRUM

    @property
    def default_work_view(self):
        preferred = "kanban" if self.is_agile else "gantt"
        other = "gantt" if self.is_agile else "kanban"
        return next((view for view in (preferred, other) if getattr(self, f"{view}_enabled")), "work")

    task_workflow = models.JSONField(default=default_task_workflow, validators=[validate_task_workflow])
    task_workflow_version = models.PositiveIntegerField(default=1, editable=False)
    products = models.ManyToManyField(
        "governance.Product", blank=True, related_name="projects", verbose_name=gettext_lazy("Products")
    )
    services = models.ManyToManyField(
        "governance.Service", blank=True, related_name="projects", verbose_name=gettext_lazy("Services")
    )
    scrum_enabled = models.BooleanField(gettext_lazy("Enable Scrum resources"), default=False)
    approach = models.CharField(
        gettext_lazy("Approach"),
        max_length=16,
        choices=ProjectApproach.choices,
        default=ProjectApproach.TRADITIONAL,
    )
    legacy_unplanned = models.BooleanField(
        default=False, editable=False, verbose_name=gettext_lazy("Legacy unplanned")
    )
    template = models.ForeignKey(
        "work.ProjectTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="projects",
        verbose_name=gettext_lazy("Project template"),
    )
    code = models.CharField(max_length=40, verbose_name=gettext_lazy("Code"))
    title = models.CharField(max_length=220, verbose_name=gettext_lazy("Title"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_projects",
        verbose_name=gettext_lazy("Unit"),
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="managed_work_projects",
        verbose_name=gettext_lazy("Lead owner"),
    )
    manager_role = models.CharField(
        gettext_lazy("Manager role"),
        max_length=16,
        choices=ProjectManagerRole.choices,
        default=ProjectManagerRole.PROJECT_MANAGER,
    )
    priority = models.CharField(
        max_length=12,
        choices=WorkPriority.choices,
        default=WorkPriority.NORMAL,
        verbose_name=gettext_lazy("Priority"),
    )
    default_scheduling_mode = models.CharField(
        max_length=6,
        choices=SchedulingMode.choices,
        default=SchedulingMode.AUTO,
        verbose_name=gettext_lazy("Default scheduling mode"),
    )
    schedule_needs_recalculation = models.BooleanField(default=False, editable=False)
    planned_start = models.DateField(verbose_name=gettext_lazy("Planned start"))
    planned_end = models.DateField(verbose_name=gettext_lazy("Planned end"))
    status = models.CharField(
        max_length=12,
        choices=ProjectStatus.choices,
        default=ProjectStatus.PLANNED,
        verbose_name=gettext_lazy("Status"),
    )
    status_note = models.TextField(blank=True, verbose_name=gettext_lazy("Status note"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    institutional_objective = models.ForeignKey(
        "governance.InstitutionalObjective",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_projects",
        help_text=gettext_lazy("The main organizational objective supported by the project."),
        verbose_name=gettext_lazy("Organizational objective"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_work_projects",
        verbose_name=gettext_lazy("Created by"),
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_work_projects",
        verbose_name=gettext_lazy("Updated by"),
    )

    @property
    def forecast_finish(self):
        """Latest due date of any task that isn't cancelled; open work already overdue can't
        finish before today (the same rule as the portfolio metrics)."""
        today = timezone.localdate()
        if "_forecast_finish" in self.__dict__:  # with_schedule_rollups
            finish, overdue = self._forecast_finish, self._leaf_overdue
        else:
            finish = self.tasks.exclude(status="CANCELLED").aggregate(value=models.Max("due_date"))["value"]
            overdue = (
                self.tasks.filter(
                    structure_type=TaskStructure.ACTIVITY, children__isnull=True, due_date__lt=today
                )
                .exclude(status__in=[TaskStatus.DONE, TaskStatus.CANCELLED])
                .exists()
            )
        return max(finish, today) if finish and overdue else finish

    @property
    def forecast_variance(self):
        finish = self.forecast_finish
        return (finish - self.planned_end).days if finish else None

    class Meta:
        verbose_name = gettext_lazy("Project")
        verbose_name_plural = gettext_lazy("Projects")
        ordering = ["status", "planned_end", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=Q(unit__isnull=True),
                name="uniq_global_work_project_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=Q(unit__isnull=False),
                name="uniq_unit_work_project_code",
            ),
            models.CheckConstraint(
                condition=Q(planned_end__gte=models.F("planned_start")),
                name="work_project_date_order",
            ),
            models.CheckConstraint(
                condition=(
                    Q(approach="TRADITIONAL", manager_role="PROJECT_MANAGER")
                    | Q(approach="SCRUM", manager_role__in=["SCRUM_MASTER", "TECHNICAL_LEAD"])
                ),
                name="work_project_approach_manager_role",
            ),
        ]
        indexes = [
            models.Index(fields=["unit", "status"], name="work_project_unit_state_idx"),
            models.Index(fields=["manager", "status"], name="work_project_mgr_state_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"

    @property
    def product_managers(self):
        from .project_configuration import project_product_managers

        return project_product_managers(self)

    @property
    def scrum_visible(self):
        return self.scrum_enabled or self.backlog_items.exists() or self.sprints.exists()

    def clean(self) -> None:
        from .scrum_services import validate_project_scrum

        validate_project_scrum(self)
        limits = self.kanban_wip_limits or {}
        if not isinstance(limits, dict) or any(
            status not in WIP_STATUSES or not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
            for status, limit in limits.items()
        ):
            raise ValidationError(
                {"kanban_wip_limits": gettext("WIP limits need a positive number for open columns.")}
            )
        if not self._state.adding and not self.is_agile:
            previous_approach = (
                type(self).objects.filter(pk=self.pk).values_list("approach", flat=True).first()
            )
            if previous_approach == ProjectApproach.SCRUM:
                from .project_configuration import validate_traditional_tasks

                validate_traditional_tasks(self)
        if self.approach == ProjectApproach.SCRUM:
            if self.manager_role not in {
                ProjectManagerRole.SCRUM_MASTER,
                ProjectManagerRole.TECHNICAL_LEAD,
            }:
                raise ValidationError(
                    {"manager_role": gettext("Select Scrum master or technical leader for agile.")}
                )
        elif self.manager_role != ProjectManagerRole.PROJECT_MANAGER:
            raise ValidationError(
                {"manager_role": gettext("Traditional approaches require a project manager.")}
            )
        self.code = self.code.strip().upper()
        if self.planned_start and self.planned_end and self.planned_end < self.planned_start:
            raise ValidationError({"planned_end": gettext("The planned end cannot precede the beginning.")})
        if self.manager_id and not _user_acts_in_scope(self.manager, self.unit_id):
            raise ValidationError(
                {
                    "manager": gettext(
                        "The principal must be active and act within the scope of the leading unit."
                    )
                }
            )
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("code", "unit_id").first()
            if previous and previous.code != self.code:
                raise ValidationError({"code": gettext("The project code is unchangeable.")})
            if previous and previous.unit_id != self.unit_id:
                raise ValidationError({"unit": gettext("The project's leading unit is immutable.")})
            if (
                self.status in TERMINAL_PROJECT_STATUSES
                and self.tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
            ):
                raise ValidationError(
                    {"status": gettext("Close or unlink all open tasks before closing the project.")}
                )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        creating = self._state.adding
        self.code = self.code.strip().upper()
        previous_approach = (
            None
            if creating
            else type(self).objects.filter(pk=self.pk).values_list("approach", flat=True).first()
        )
        super().save(*args, **kwargs)
        # A template that brings its own deliveries replaces the default one (tasks can't be deleted).
        if not self.is_agile and (
            (creating and not getattr(self, "_skip_main_delivery", False))
            or (
                previous_approach == ProjectApproach.SCRUM
                and not self.tasks.filter(structure_type="PACKAGE", parent__isnull=True).exists()
            )
        ):
            _create_main_delivery(self)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Projects cannot be deleted; end the life cycle."))

    @property
    def progress_percent(self) -> int:
        if "_leaf_total" in self.__dict__:  # with_schedule_rollups
            total = self._leaf_total
            done = leaf_done_share(
                total,
                self._leaf_done,
                self._leaf_estimated,
                self._leaf_hours,
                self._leaf_done_estimated,
                self._leaf_done_hours,
            )
        else:
            leaves = list(
                self.tasks.filter(structure_type=TaskStructure.ACTIVITY, children__isnull=True)
                .exclude(status=TaskStatus.CANCELLED)
                .only("status", "estimated_hours", "percent_complete")
            )
            total, done = (
                len(leaves),
                leaves_done_share((t.status, t.estimated_hours, t.percent_complete) for t in leaves),
            )
        if not total:
            return 100 if self.status == ProjectStatus.COMPLETED else 0
        return round(done * 100 / total)

    @property
    def health(self) -> str:
        return self.health_from_tasks(self.tasks.all())

    def health_from_tasks(self, tasks, *, today=None) -> str:
        """Use the same health rules for a project and batched portfolio queries."""
        return self._health(tasks, today)[0]

    def health_signal(self) -> tuple[str, str]:
        """Health state and the reason behind it (empty when on track or closed)."""
        state, cause, count = self._health(self.tasks.all(), None)
        if cause == "ended":
            return state, gettext("The planned end date has passed.")
        if cause == "overdue":
            return state, ngettext(
                "%(count)d open task is past its due date.",
                "%(count)d open tasks are past their due date.",
                count,
            ) % {"count": count}
        if cause == "blocked":
            return state, ngettext("%(count)d task is blocked.", "%(count)d tasks are blocked.", count) % {
                "count": count
            }
        if cause == "incomplete":
            return state, gettext("The planned end is less than two weeks away and work is not complete.")
        return state, ""

    def _health(self, tasks, today) -> tuple[str, str, int]:
        """Health state, the rule that set it and how many tasks tripped that rule."""
        if self.status in TERMINAL_PROJECT_STATUSES:
            return self.status, "", 0
        today = today or timezone.localdate()
        if self.planned_end < today:
            return "OVERDUE", "ended", 0
        tasks = list(tasks)
        open_tasks = [task for task in tasks if task.status not in TERMINAL_TASK_STATUSES]
        overdue = sum(bool(task.due_date and task.due_date < today) for task in open_tasks)
        if overdue:
            return "OVERDUE", "overdue", overdue
        blocked = sum(task.status == TaskStatus.BLOCKED for task in open_tasks)
        if blocked:
            return "ATTENTION", "blocked", blocked
        if self.planned_end <= today + timedelta(days=14):
            parents = {task.parent_id for task in tasks}
            leaves = [
                task
                for task in tasks
                if task.structure_type == TaskStructure.ACTIVITY
                and task.pk not in parents
                and task.status != TaskStatus.CANCELLED
            ]
            progress = (
                round(
                    leaves_done_share(
                        (task.status, task.estimated_hours, task.percent_complete) for task in leaves
                    )
                    * 100
                    / len(leaves)
                )
                if leaves
                else 0
            )
            if progress < 100:
                return "ATTENTION", "incomplete", 0
        return "ON_TRACK", "", 0


class ProjectMember(TimeStampedUUIDModel):
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="memberships", verbose_name=gettext_lazy("Project")
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="work_project_memberships",
        verbose_name=gettext_lazy("User"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_project_memberships",
        verbose_name=gettext_lazy("Unit"),
    )
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="added_work_project_memberships",
        verbose_name=gettext_lazy("Added by"),
    )
    allocation_percent = models.PositiveSmallIntegerField(
        gettext_lazy("Allocation (%)"),
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text=gettext_lazy("Share of the person's working day available to this project."),
    )

    class Meta:
        verbose_name = gettext_lazy("Project member")
        verbose_name_plural = gettext_lazy("Project members")
        ordering = ["project", "user__first_name", "user__username"]
        constraints = [models.UniqueConstraint(fields=["project", "user"], name="uniq_work_project_member")]

    def clean(self) -> None:
        if self.user_id and not _user_acts_in_scope(self.user, self.unit_id):
            raise ValidationError(
                {"user": gettext("The member must be active and act in the unit it represents.")}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.user_id == self.project.manager_id:
            raise ValidationError(
                gettext("Change the person responsible for the project before removing them from the team.")
            )
        if (
            self.project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
            .filter(assignee_id=self.user_id)
            .exists()
        ):
            raise ValidationError(gettext("Reassign open tasks before removing the member."))
        return super().delete(*args, **kwargs)


class Task(TimeStampedUUIDModel):
    planning_started_at = models.DateTimeField(null=True, blank=True, editable=False)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name=gettext_lazy("Parent item"),
    )
    structure_type = models.CharField(
        gettext_lazy("Structure"),
        max_length=16,
        choices=TaskStructure.choices,
        default=TaskStructure.ACTIVITY,
    )
    position = models.PositiveIntegerField(gettext_lazy("Order in hierarchy"), default=0)
    board_position = models.PositiveIntegerField(
        default=0, editable=False, verbose_name=gettext_lazy("Board position")
    )
    acceptance_criteria = models.TextField(gettext_lazy("Acceptance criteria"), blank=True)
    estimated_hours = models.DecimalField(
        gettext_lazy("Estimated effort (hours)"),
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text=gettext_lazy(
            "Optional. Weighs the task in project progress; logged time is compared with it."
        ),
    )
    custom_values = models.JSONField(gettext_lazy("Custom fields"), default=dict, blank=True)
    # Chosen at creation and kept: it defines part of custom_values.
    template = models.ForeignKey(
        "work.TaskTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="tasks",
        verbose_name=gettext_lazy("Task template"),
    )
    percent_complete = models.PositiveSmallIntegerField(
        gettext_lazy("Percent complete"),
        default=0,
        validators=[MaxValueValidator(100)],
        help_text=gettext_lazy(
            "Reported progress of started work. Completed tasks count as 100% and tasks to do as 0%."
        ),
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tasks",
        verbose_name=gettext_lazy("Project"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_tasks",
        verbose_name=gettext_lazy("Unit"),
    )
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    priority = models.CharField(
        max_length=12,
        choices=WorkPriority.choices,
        default=WorkPriority.NORMAL,
        verbose_name=gettext_lazy("Priority"),
    )
    status = models.CharField(
        max_length=16,
        choices=TaskStatus.choices,
        default=TaskStatus.TODO,
        verbose_name=gettext_lazy("Status"),
    )
    kind = models.CharField(
        max_length=16, choices=TaskKind.choices, default=TaskKind.EXECUTE, verbose_name=gettext_lazy("List")
    )
    origin = models.CharField(
        max_length=16,
        choices=TaskOrigin.choices,
        default=TaskOrigin.MANUAL,
        verbose_name=gettext_lazy("Origin"),
    )
    domain = models.CharField(max_length=80, blank=True, verbose_name=gettext_lazy("Domain"))
    scheduling_mode = models.CharField(
        max_length=6,
        choices=SchedulingMode.choices,
        default=SchedulingMode.MANUAL,
        verbose_name=gettext_lazy("Scheduling mode"),
    )
    working_duration = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(36500)],
        verbose_name=gettext_lazy("Duration (working days)"),
    )
    earliest_start = models.DateField(
        null=True, blank=True, verbose_name=gettext_lazy("Start no earlier than")
    )
    deadline = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
    start_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Scheduled start"))
    due_date = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Due date"))
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_work_tasks",
        verbose_name=gettext_lazy("Assignee"),
    )
    # A process step performed by a position: the assignee follows whoever occupies it (core.holders).
    assignee_holder = holder_field(gettext_lazy("Assignee position"))
    required_role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="required_work_tasks",
        verbose_name=gettext_lazy("Required role"),
    )
    required_capability = models.ForeignKey(
        Capability,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="required_work_tasks",
        verbose_name=gettext_lazy("Required capability"),
    )
    status_note = models.TextField(blank=True, verbose_name=gettext_lazy("Status note"))
    claimed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Claimed at"))
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Closing date"))
    source_type = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Source type"))
    source_object_id = models.CharField(
        max_length=80, blank=True, verbose_name=gettext_lazy("Source object id")
    )
    source_key = models.CharField(
        max_length=255, unique=True, null=True, blank=True, verbose_name=gettext_lazy("Source key")
    )
    source_url = models.CharField(max_length=500, blank=True, verbose_name=gettext_lazy("Source url"))
    source_managed = models.BooleanField(default=False, verbose_name=gettext_lazy("Source managed"))
    source_snapshot = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Source snapshot"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_work_tasks",
        verbose_name=gettext_lazy("Created by"),
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_work_tasks",
        verbose_name=gettext_lazy("Updated by"),
    )

    @property
    def schedule_warnings(self) -> list[str]:
        from .project_services import WorkCalendar, dependency_bound, execution_start

        warnings = []
        if self.deadline and not self.is_terminal and self.deadline < timezone.localdate():
            warnings.append(gettext("Task deadline has passed."))
        if self.start_date and self.earliest_start and self.start_date < self.earliest_start:
            warnings.append(gettext("Scheduled start precedes the earliest-start constraint."))
        if self.due_date and self.deadline and self.due_date > self.deadline:
            from .adapters import get_adapter

            # A source may name its deadline (a process step's).
            adapter = get_adapter(self.source_type) if self.source_managed else None
            warnings.append(
                str(
                    getattr(adapter, "deadline_warning", "")
                    or gettext("Scheduled finish exceeds the task deadline.")
                )
            )
        if self.project_id and self.due_date and self.due_date > self.project.planned_end:
            warnings.append(gettext("Scheduled finish exceeds the approved project target."))
        if self.project_id and self.start_date and self.due_date:
            dependencies = getattr(self, "_schedule_dependencies", None)
            if dependencies is None:
                dependencies = list(
                    self.incoming_dependencies.select_related("predecessor").prefetch_related(
                        "predecessor__activities"
                    )
                )
            if dependencies:
                calendar = WorkCalendar(self.project)
                for dep in dependencies:
                    predecessor = dep.predecessor
                    finish = (
                        timezone.localtime(predecessor.closed_at).date()
                        if predecessor.status == TaskStatus.DONE and predecessor.closed_at
                        else predecessor.due_date
                    )
                    bound = dependency_bound(
                        dep,
                        execution_start(predecessor) or predecessor.start_date,
                        finish,
                        calendar,
                    )
                    event = self.start_date if dep.dependency_type[1] == "S" else self.due_date
                    if bound and event < bound:
                        warnings.append(gettext("Scheduled dates conflict with a dependency."))
                        break
        return warnings

    class Meta:
        verbose_name = gettext_lazy("Task")
        verbose_name_plural = gettext_lazy("Tasks")
        ordering = [
            "status",
            priority_rank(),
            "due_date",
            "title",
            "pk",
        ]
        constraints = [
            models.CheckConstraint(
                condition=~(Q(required_role__isnull=False) & Q(required_capability__isnull=False)),
                name="work_task_one_requirement",
            ),
            models.CheckConstraint(
                condition=(
                    Q(assignee__isnull=False)
                    | Q(required_role__isnull=False)
                    | Q(required_capability__isnull=False)
                    | Q(project__isnull=False)
                ),
                name="work_task_has_assignment_target",
            ),
            models.CheckConstraint(
                condition=Q(start_date__isnull=True)
                | Q(due_date__isnull=True)
                | Q(due_date__gte=models.F("start_date")),
                name="work_task_date_order",
            ),
        ]
        indexes = [
            models.Index(fields=["assignee", "status", "due_date"], name="work_task_assignee_idx"),
            models.Index(fields=["unit", "status", "due_date"], name="work_task_unit_state_idx"),
            models.Index(fields=["project", "status"], name="work_task_project_state_idx"),
            models.Index(fields=["origin", "status"], name="work_task_origin_state_idx"),
            models.Index(fields=["source_type", "status"], name="work_task_source_state_idx"),
            models.Index(fields=["due_date"], name="work_task_due_date_idx"),
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES

    @property
    def completion_managed_by_source(self) -> bool:
        # Risk mitigation actions and process instance tasks are executed here; their source observes
        # completion.
        return self.source_managed and self.source_type not in {
            "governance.risktreatmentaction",
            "governance.processtoken",
        }

    @property
    def audit_digest_fields(self):
        """What the audit trail, which can never be erased, keeps of this task as a keyed digest, not in clear:
        a task the process engine creates carries its case (the filled documentation, the values of its fields,
        and in its snapshot the recipe of a manual task's description) for the process operators only. Its
        title stays, as it names the task in the history."""
        from .source_adapters import ProcessTokenAdapter

        if self.source_type != ProcessTokenAdapter.source_type:
            return ()
        return {"description", "custom_values", "source_snapshot"}

    @property
    def display_title(self):
        """Title in the reader's language: the project's main delivery or a source-generated title."""
        if self.parent_id is None and self.project_id and self.title in _main_delivery_titles():
            return gettext("Main delivery")
        from core.localization import render_text

        return render_text(self._recipe("title"), self.title)

    @property
    def title_text(self):
        """The title as lazy text, for notifications re-rendered in each reader's language."""
        from core.localization import thaw_text

        return thaw_text(self._recipe("title"), self.title)

    @property
    def display_description(self):
        from core.localization import render_text

        return render_text(self._recipe("description"), self.description)

    @property
    def source_state(self):
        """The status at the source in the reader's language."""
        from core.localization import render_text

        state = self.source_snapshot.get("state") or ""
        return render_text(self.source_snapshot.get("state_i18n"), gettext(state) if state else "")

    def _recipe(self, field):
        snapshot = self.source_snapshot or {}
        # Editing the generated text by hand drops its recipe.
        if snapshot.get(f"{field}_i18n_text", getattr(self, field)) != getattr(self, field):
            return None
        return snapshot.get(f"{field}_i18n")

    @property
    def unassigned_label(self):
        return (
            gettext("Task pool")
            if self.required_role_id or self.required_capability_id
            else gettext("Unassigned")
        )

    @property
    def is_overdue(self) -> bool:
        return bool(self.due_date and not self.is_terminal and self.due_date < timezone.localdate())

    @property
    def domain_label(self) -> str:
        from .source_adapters import domain_label

        label = domain_label(self.domain)
        return label if label != self.domain else self.source_snapshot.get("domain_label", "") or self.domain

    def _assignee_meets_requirement(self) -> bool:
        if not self.assignee_id:
            return True
        assignments = _scope_assignments(self.assignee, self.unit_id)
        if self.required_role_id:
            return assignments.filter(role_id=self.required_role_id).exists()
        if self.required_capability_id:
            from core.permissions import has_action_capability

            from .permissions import required_capability_action

            scope = str(self.unit_id) if self.unit_id else ""
            return has_action_capability(
                self.assignee,
                self.required_capability_id,
                required_capability_action(self.required_capability_id),
                unit_id=scope,
            )
        return True

    def clean(self, *, dependencies=None) -> None:
        if (
            self.pk
            and (self.project_id or self.structure_type != TaskStructure.ACTIVITY)
            and self.planning_action_links.exists()
        ):
            raise ValidationError(
                gettext("Regularize the action links before changing the activity structure.")
            )
        if self.project_id and hasattr(self, "routine_occurrence"):
            raise ValidationError(gettext("A routine occurrence cannot belong to a project."))
        from .project_services import validate_structure

        validate_structure(self, dependencies=dependencies)
        from .scrum_services import validate_backlog_structure

        validate_backlog_structure(self)
        if self.required_role_id and self.required_capability_id:
            raise ValidationError(gettext("Select either a required role or a required permission."))
        if self.required_role_id and not self.required_role.active:
            raise ValidationError({"required_role": gettext("The required role must be active.")})
        if (
            not self.assignee_id
            and not (self.required_role_id or self.required_capability_id)
            and not (self.project_id and self.project.is_agile)
        ):
            raise ValidationError(gettext("Select an assignee or an assignment requirement."))
        if self.assignee_id and not self.assignee.is_active:
            raise ValidationError({"assignee": gettext("The person responsible must be active.")})
        if not self._assignee_meets_requirement():
            raise ValidationError(
                {
                    "assignee": gettext(
                        "The person responsible does not have the function required in this scope."
                    )
                }
            )
        if self.start_date and self.due_date and self.due_date < self.start_date:
            raise ValidationError({"due_date": gettext("Due date cannot precede the scheduled start.")})
        if self.custom_values or self.template_id:
            from .custom_fields import clean_custom_values

            # Types and keys only: required fields are enforced where values are edited. A template
            # is checked even without values: moving the task may pair it with a clashing project.
            self.custom_values = clean_custom_values(
                self.project,
                self.custom_values,
                template=self.template,
                current=self.custom_values,
                enforce_required=False,
            )
        if self.project_id:
            allowed_units = {
                self.project.unit_id,
                *self.project.memberships.values_list("unit_id", flat=True),
            }
            if self.unit_id not in allowed_units:
                raise ValidationError(
                    {"unit": gettext("The execution unit must be represented on the project team.")}
                )
            if self.status not in TERMINAL_TASK_STATUSES and self.project.status in TERMINAL_PROJECT_STATUSES:
                raise ValidationError({"project": gettext("Closed project cannot have open task.")})
            if self.start_date and self.start_date < self.project.planned_start:
                raise ValidationError(
                    {"start_date": gettext("Scheduled start cannot precede the project start.")}
                )
            if (
                self.assignee_id
                and self.assignee_id != self.project.manager_id
                and not self.project.memberships.filter(user_id=self.assignee_id).exists()
            ):
                raise ValidationError(
                    {"assignee": gettext("The person responsible must be part of the project team.")}
                )
        if self.source_managed and not self.source_key:
            raise ValidationError({"source_key": gettext("Module-managed task requires source key.")})
        if self.origin == TaskOrigin.MANUAL and self.source_managed:
            raise ValidationError({"origin": gettext("Manual task cannot have an external life cycle.")})
        if self.status in TERMINAL_TASK_STATUSES and not self.closed_at:
            raise ValidationError({"closed_at": gettext("Closed task requires closing date.")})
        if self.status not in TERMINAL_TASK_STATUSES and self.closed_at:
            raise ValidationError({"closed_at": gettext("Open task cannot have closing date.")})

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        from .hierarchy import resolve_parent, validate_hierarchy
        from .project_services import lock_graph

        lock_graph()
        resolve_parent(self)
        validate_hierarchy(self)
        # The workflow status bounds reported progress: done is complete, to do has not started.
        self.percent_complete = (
            100
            if self.status == TaskStatus.DONE
            else 0
            if self.status == TaskStatus.TODO
            else min(self.percent_complete or 0, 99)
        )
        if kwargs.get("update_fields") is not None and "status" in kwargs["update_fields"]:
            kwargs["update_fields"] = {*kwargs["update_fields"], "percent_complete"}
        if not (self.assignee_id or self.required_role_id or self.required_capability_id) and not (
            self.project_id and self.project.is_agile
        ):
            raise ValidationError(gettext("Select an assignee or an assignment requirement."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Tasks cannot be deleted; cancel the task."))


class TaskPoolPolicy(TimeStampedUUIDModel):
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
        verbose_name=gettext_lazy("Unit"),
    )
    required_role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
        verbose_name=gettext_lazy("Required role"),
    )
    required_capability = models.ForeignKey(
        Capability,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
        verbose_name=gettext_lazy("Required capability"),
    )
    self_claim_enabled = models.BooleanField(default=False, verbose_name=gettext_lazy("Self claim enabled"))
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="configured_task_pool_policies",
        verbose_name=gettext_lazy("Configured by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Task pool policy")
        verbose_name_plural = gettext_lazy("Task pool policies")
        ordering = ["unit__code", "required_role__name", "required_capability__name"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(required_role__isnull=False) & Q(required_capability__isnull=True))
                    | (Q(required_role__isnull=True) & Q(required_capability__isnull=False))
                ),
                name="work_pool_exact_requirement",
            ),
            models.UniqueConstraint(
                fields=["unit", "required_role"],
                condition=Q(unit__isnull=False, required_role__isnull=False),
                name="uniq_unit_role_work_pool",
            ),
            models.UniqueConstraint(
                fields=["required_role"],
                condition=Q(unit__isnull=True, required_role__isnull=False),
                name="uniq_global_role_work_pool",
            ),
            models.UniqueConstraint(
                fields=["unit", "required_capability"],
                condition=Q(unit__isnull=False, required_capability__isnull=False),
                name="uniq_unit_cap_work_pool",
            ),
            models.UniqueConstraint(
                fields=["required_capability"],
                condition=Q(unit__isnull=True, required_capability__isnull=False),
                name="uniq_global_cap_work_pool",
            ),
        ]

    def clean(self) -> None:
        if bool(self.required_role_id) == bool(self.required_capability_id):
            raise ValidationError(gettext("Select exactly a role or permission."))
        if self.required_role_id and not self.required_role.active:
            raise ValidationError({"required_role": gettext("The task pool role must be active.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class TaskTimeEntry(TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="time_entries", verbose_name=gettext_lazy("Task")
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="task_time_entries",
        verbose_name=gettext_lazy("Person"),
    )
    spent_on = models.DateField(verbose_name=gettext_lazy("Date"))
    hours = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.25")), MaxValueValidator(Decimal("24"))],
        verbose_name=gettext_lazy("Hours"),
    )
    note = models.CharField(max_length=240, blank=True, verbose_name=gettext_lazy("Note"))

    class Meta:
        verbose_name = gettext_lazy("Time entry")
        verbose_name_plural = gettext_lazy("Time entries")
        ordering = ["-spent_on", "-created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class TaskChecklistItem(TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="checklist", verbose_name=gettext_lazy("Task")
    )
    title = models.CharField(max_length=240, verbose_name=gettext_lazy("Title"))
    position = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Position"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="completed_task_checklist_items",
        verbose_name=gettext_lazy("Completed by"),
    )
    not_applicable_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Not applicable reason"))

    class Meta:
        verbose_name = gettext_lazy("Task checklist item")
        verbose_name_plural = gettext_lazy("Task checklist items")
        ordering = ["position", "created_at"]
        constraints = [models.UniqueConstraint(fields=["task", "position"], name="uniq_task_check_position")]

    @property
    def completed(self) -> bool:
        return self.completed_at is not None

    @property
    def not_applicable(self) -> bool:
        return bool(self.not_applicable_reason)

    def clean(self) -> None:
        if self.task_id and self.task.is_terminal:
            raise ValidationError(gettext("The checklist of a closed task is unchangeable."))
        if bool(self.completed_at) != bool(self.completed_by_id):
            raise ValidationError(
                gettext("Conclusion and author of the checklist should be registered together.")
            )
        if self.not_applicable_reason and self.completed_at:
            raise ValidationError(gettext("An item marked not applicable cannot also be completed."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.task.is_terminal:
            raise ValidationError(gettext("The checklist of a closed task is unchangeable."))
        return super().delete(*args, **kwargs)


class TaskFollower(TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="followers", verbose_name=gettext_lazy("Task")
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="followed_work_tasks",
        verbose_name=gettext_lazy("User"),
    )

    class Meta:
        verbose_name = gettext_lazy("Task follower")
        verbose_name_plural = gettext_lazy("Task followers")
        constraints = [models.UniqueConstraint(fields=["task", "user"], name="uniq_work_task_follower")]


class ImmutableComment:
    """A comment is history: written once, never edited or deleted."""

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("Comments are immutable."))
        self.body = self.body.strip()
        if not self.body:
            raise ValidationError({"body": gettext("Write the comment.")})
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Comments belong to the history and cannot be deleted."))


class TaskComment(ImmutableComment, TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="comments", verbose_name=gettext_lazy("Task")
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="work_task_comments",
        verbose_name=gettext_lazy("Author"),
    )
    body = models.TextField(verbose_name=gettext_lazy("Content"))

    class Meta:
        verbose_name = gettext_lazy("Task comment")
        verbose_name_plural = gettext_lazy("Task comments")
        ordering = ["created_at"]


class DiscussedRecord(models.TextChoices):
    """Governance and compliance records that carry comments and followers (see work.discussion)."""

    RISK = "risk", gettext_lazy("Risk")
    CONTRACT = "contract", gettext_lazy("Contract")
    DECISION = "decision", gettext_lazy("Decision")
    FINDING = "finding", gettext_lazy("Finding")


class RecordFollower(TimeStampedUUIDModel):
    kind = models.CharField(
        max_length=16, choices=DiscussedRecord.choices, verbose_name=gettext_lazy("Record type")
    )
    record_id = models.UUIDField(verbose_name=gettext_lazy("Record"))
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="followed_records",
        verbose_name=gettext_lazy("User"),
    )

    class Meta:
        verbose_name = gettext_lazy("Record follower")
        verbose_name_plural = gettext_lazy("Record followers")
        constraints = [
            models.UniqueConstraint(fields=["kind", "record_id", "user"], name="uniq_work_record_follower")
        ]


class RecordComment(ImmutableComment, TimeStampedUUIDModel):
    kind = models.CharField(
        max_length=16, choices=DiscussedRecord.choices, verbose_name=gettext_lazy("Record type")
    )
    record_id = models.UUIDField(verbose_name=gettext_lazy("Record"))
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="record_comments",
        verbose_name=gettext_lazy("Author"),
    )
    body = models.TextField(verbose_name=gettext_lazy("Content"))

    class Meta:
        verbose_name = gettext_lazy("Record comment")
        verbose_name_plural = gettext_lazy("Record comments")
        ordering = ["created_at"]
        indexes = [models.Index(fields=["kind", "record_id"], name="work_record_comment_record")]


def task_attachment_upload_path(instance: TaskAttachment, filename: str) -> str:
    suffix = Path(filename).suffix.casefold()
    return f"work/tasks/{instance.task_id}/{timezone.localdate():%Y/%m}/{uuid.uuid4()}{suffix}"


class TaskAttachment(TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="attachments", verbose_name=gettext_lazy("Task")
    )
    comment = models.ForeignKey(
        TaskComment,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attachments",
        verbose_name=gettext_lazy("Comment"),
    )
    file = models.FileField(
        upload_to=task_attachment_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("Attachment"),
    )
    original_name = models.CharField(max_length=255, verbose_name=gettext_lazy("Original name"))
    mime_type = models.CharField(max_length=120, verbose_name=gettext_lazy("Mime type"))
    size = models.PositiveBigIntegerField(verbose_name=gettext_lazy("Size"))
    sha256 = models.CharField(max_length=64, verbose_name=gettext_lazy("Sha256"))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_work_task_attachments",
        verbose_name=gettext_lazy("Uploaded by"),
    )
    removed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Removed at"))
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="removed_work_task_attachments",
        verbose_name=gettext_lazy("Removed by"),
    )

    class Meta:
        verbose_name = gettext_lazy("Task attachment")
        verbose_name_plural = gettext_lazy("Task attachments")
        ordering = ["created_at"]

    def __str__(self) -> str:
        return self.original_name

    @property
    def available(self) -> bool:
        return bool(self.file and not self.removed_at)

    def clean(self) -> None:
        if self.comment_id and self.comment.task_id != self.task_id:
            raise ValidationError({"comment": gettext("The comment must belong to the same task.")})
        if bool(self.removed_at) != bool(self.removed_by_id):
            raise ValidationError(
                gettext("Withdrawal and author of the withdrawal must be recorded together.")
            )

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("Attachments must be removed to preserve their metadata."))


class TaskActivity(TimeStampedUUIDModel):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="activities", verbose_name=gettext_lazy("Task")
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_task_activities",
        verbose_name=gettext_lazy("Actor"),
    )
    event_type = models.CharField(max_length=40, verbose_name=gettext_lazy("Event type"))
    description = models.CharField(max_length=500, verbose_name=gettext_lazy("Description"))
    metadata = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Metadata"))

    class Meta:
        verbose_name = gettext_lazy("Task activity")
        verbose_name_plural = gettext_lazy("Task activities")
        ordering = ["created_at"]

    @property
    def display_description(self) -> str:
        from core.localization import render_text

        # Rows stored before recipes existed hold the English msgid; translate those on display.
        fallback = gettext(self.description) if self.description else ""
        return render_text(self.metadata.get("i18n"), fallback)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("History events are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("History events cannot be deleted."))


class ProjectActivity(TimeStampedUUIDModel):
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="activities", verbose_name=gettext_lazy("Project")
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_project_activities",
        verbose_name=gettext_lazy("Actor"),
    )
    event_type = models.CharField(max_length=40, verbose_name=gettext_lazy("Event type"))
    description = models.CharField(max_length=500, verbose_name=gettext_lazy("Description"))
    metadata = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Metadata"))

    class Meta:
        verbose_name = gettext_lazy("Project activity")
        verbose_name_plural = gettext_lazy("Project activities")
        ordering = ["created_at"]

    @property
    def display_description(self) -> str:
        from core.localization import render_text

        return render_text(self.metadata.get("i18n"), self.description)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("History events are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("History events cannot be deleted."))


class PlanningActionProjectLink(TimeStampedUUIDModel):
    scope_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="project_links",
        verbose_name=gettext_lazy("Plan action"),
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        related_name="planning_action_links",
        verbose_name=gettext_lazy("Project"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Created by")
    )

    class Meta:
        verbose_name = gettext_lazy("Planning action project link")
        verbose_name_plural = gettext_lazy("Planning action project links")
        constraints = [
            models.UniqueConstraint(fields=["action", "project"], name="uniq_planning_action_project")
        ]


# Models are kept in a separate module to keep operational tasks focused.
from .ppm_models import (  # noqa: E402, F401
    ExecutiveReport,
    ManagementMembership,
    ManagementPortfolio,
    ManagementRelation,
    Program,
)
from .project_models import (  # noqa: E402, F401
    CalendarException,
    ProjectChange,
    ProjectCharter,
    ProjectCost,
    ProjectRisk,
    ProjectStakeholder,
    ProjectTemplate,
    ProjectTemplateCost,
    ProjectTemplateDependency,
    ProjectTemplateItem,
    ProjectTemplateRisk,
    ProjectTemplateStakeholder,
    SavedTaskFilter,
    ScheduleBaseline,
    TaskDependency,
    TaskFieldDefinition,
    TaskFieldType,
    TaskTemplate,
)
from .release_models import (  # noqa: E402, F401
    ProjectReleaseLink,
    ReleaseDelivery,
    VersionProject,
)
from .scrum_models import BacklogItem, Sprint, SprintItem  # noqa: E402, F401


def with_schedule_rollups(queryset):
    """Annotate what forecast_finish and progress_percent would otherwise query per project."""
    from django.db.models import Count, Max, OuterRef, Subquery, Sum
    from django.db.models.functions import Coalesce

    tasks = Task.objects.filter(project=OuterRef("pk")).order_by().values("project")
    leaves = tasks.filter(structure_type=TaskStructure.ACTIVITY, children__isnull=True).exclude(
        status=TaskStatus.CANCELLED
    )
    estimated = leaves.filter(estimated_hours__gt=0)

    def count(rows):
        return Coalesce(Subquery(rows.annotate(n=Count("pk")).values("n")), 0)

    def hours(rows):
        return Coalesce(
            Subquery(rows.annotate(n=Sum("estimated_hours")).values("n")),
            Decimal(0),
            output_field=models.DecimalField(),
        )

    # Completed fraction of each leaf (completion()): done is whole, otherwise the reported percent.
    share = models.ExpressionWrapper(
        models.Case(
            models.When(status=TaskStatus.DONE, then=models.Value(100)),
            default=models.F("percent_complete"),
            output_field=models.FloatField(),
        )
        / models.Value(100.0),
        output_field=models.FloatField(),
    )

    def done(rows, weight=None):
        value = share * models.F("estimated_hours") if weight else share
        return Coalesce(
            Subquery(rows.annotate(n=Sum(value, output_field=models.FloatField())).values("n")),
            0.0,
            output_field=models.FloatField(),
        )

    return queryset.annotate(
        _forecast_finish=Subquery(
            tasks.exclude(status="CANCELLED").annotate(value=Max("due_date")).values("value")
        ),
        _leaf_total=count(leaves),
        _leaf_overdue=count(leaves.exclude(status=TaskStatus.DONE).filter(due_date__lt=timezone.localdate())),
        _leaf_done=done(leaves),
        _leaf_estimated=count(estimated),
        _leaf_hours=hours(estimated),
        _leaf_done_estimated=done(estimated),
        _leaf_done_hours=done(estimated, weight=True),
    )


from .flow_models import CalendarDay  # noqa: E402, F401
from .routine_models import (  # noqa: E402, F401
    PlanningActionRoutineLink,
    PlanningActionTaskLink,
    Routine,
    RoutineOccurrence,
    RoutinePause,
    RoutineSchedule,
)

register_held(Task, "assignee", ~Q(status__in=TERMINAL_TASK_STATUSES))
