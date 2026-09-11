from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    AccessRole,
    Capability,
    OrganizationUnit,
    RoleAssignment,
    TimeStampedUUIDModel,
)


class WorkPriority(models.TextChoices):
    LOW = "LOW", "Baixa"
    NORMAL = "NORMAL", "Normal"
    HIGH = "HIGH", "Alta"
    URGENT = "URGENT", "Urgente"


class ProjectStatus(models.TextChoices):
    PLANNED = "PLANNED", "Planejado"
    ACTIVE = "ACTIVE", "Ativo"
    PAUSED = "PAUSED", "Pausado"
    COMPLETED = "COMPLETED", "Concluído"
    CANCELLED = "CANCELLED", "Cancelado"


class ProjectApproach(models.TextChoices):
    TRADITIONAL = "TRADITIONAL", "Tradicional"
    HYBRID = "HYBRID", "Tradicional + OKR"
    SCRUM = "SCRUM", "Ágil"


class ProjectManagerRole(models.TextChoices):
    PROJECT_MANAGER = "PROJECT_MANAGER", "Gestor de projeto"
    SCRUM_MASTER = "SCRUM_MASTER", "Scrum Master"
    TECHNICAL_LEAD = "TECHNICAL_LEAD", "Líder técnico"


class TaskStructure(models.TextChoices):
    PACKAGE = "PACKAGE", "Entrega ou pacote de trabalho"
    ACTIVITY = "ACTIVITY", "Tarefa"
    MILESTONE = "MILESTONE", "Marco"


class TaskStatus(models.TextChoices):
    TODO = "TODO", "A fazer"
    IN_PROGRESS = "IN_PROGRESS", "Em andamento"
    WAITING = "WAITING", "Aguardando"
    BLOCKED = "BLOCKED", "Bloqueada"
    DONE = "DONE", "Concluída"
    CANCELLED = "CANCELLED", "Cancelada"


class TaskOrigin(models.TextChoices):
    MANUAL = "MANUAL", "Manual"
    MODULE = "MODULE", "Módulo"
    OPERATION = "OPERATION", "Operação"


class TaskKind(models.TextChoices):
    EXECUTE = "EXECUTE", "Executar"
    REVIEW = "REVIEW", "Revisar"
    FOLLOW_UP = "FOLLOW_UP", "Acompanhar"
    ALERT = "ALERT", "Tratar alerta"


TERMINAL_TASK_STATUSES = {TaskStatus.DONE, TaskStatus.CANCELLED}
TERMINAL_PROJECT_STATUSES = {ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}


def _scope_assignments(user, unit_id):
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if unit_id:
        return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id))
    return assignments.filter(unit__isnull=True)


def _user_acts_in_scope(user, unit_id) -> bool:
    return bool(user and user.is_active and _scope_assignments(user, unit_id).exists())


class Project(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        "governance.Product", blank=True, related_name="projects", verbose_name="Produtos"
    )
    scrum_enabled = models.BooleanField("Habilitar recursos Scrum", default=False)
    approach = models.CharField(
        "Abordagem", max_length=16, choices=ProjectApproach.choices, default=ProjectApproach.TRADITIONAL
    )
    legacy_unplanned = models.BooleanField(default=False, editable=False)
    code = models.CharField(max_length=40)
    title = models.CharField(max_length=220)
    description = models.TextField()
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_projects",
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="managed_work_projects",
        verbose_name="Responsável principal",
    )
    manager_role = models.CharField(
        "Papel do responsável principal",
        max_length=16,
        choices=ProjectManagerRole.choices,
        default=ProjectManagerRole.PROJECT_MANAGER,
    )
    product_manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="product_managed_work_projects",
        verbose_name="Gestor de produto",
    )
    priority = models.CharField(
        max_length=12,
        choices=WorkPriority.choices,
        default=WorkPriority.NORMAL,
    )
    planned_start = models.DateField()
    planned_end = models.DateField()
    status = models.CharField(
        max_length=12,
        choices=ProjectStatus.choices,
        default=ProjectStatus.PLANNED,
    )
    status_note = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    institutional_objective = models.ForeignKey(
        "governance.InstitutionalObjective",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_projects",
        help_text="OEI preponderante atendido pelo projeto (portfólio estratégico do PEI).",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_work_projects",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_work_projects",
    )

    class Meta:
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
                    Q(approach__in=["TRADITIONAL", "HYBRID"], manager_role="PROJECT_MANAGER")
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
    def scrum_visible(self):
        return self.scrum_enabled or self.backlog_items.exists() or self.sprints.exists()

    def clean(self) -> None:
        from .scrum_services import validate_project_scrum

        validate_project_scrum(self)
        if self.approach == ProjectApproach.SCRUM:
            if self.manager_role not in {
                ProjectManagerRole.SCRUM_MASTER,
                ProjectManagerRole.TECHNICAL_LEAD,
            }:
                raise ValidationError({"manager_role": "Selecione Scrum Master ou Líder técnico para Ágil."})
        elif self.manager_role != ProjectManagerRole.PROJECT_MANAGER:
            raise ValidationError({"manager_role": "As abordagens tradicionais exigem um gestor de projeto."})
        if not self._state.adding:
            if self.approach == ProjectApproach.TRADITIONAL and self.okr_cycles.exists():
                raise ValidationError(
                    "Um projeto com ciclos OKR deve manter abordagem Tradicional + OKR ou Ágil."
                )
            if (
                self.planned_start
                and self.planned_end
                and self.okr_cycles.filter(
                    Q(start_date__lt=self.planned_start) | Q(end_date__gt=self.planned_end)
                ).exists()
            ):
                raise ValidationError("O período deixaria ciclos OKR fora do projeto.")
        self.code = self.code.strip().upper()
        if self.planned_start and self.planned_end and self.planned_end < self.planned_start:
            raise ValidationError({"planned_end": "O fim planejado não pode anteceder o início."})
        if self.manager_id and not _user_acts_in_scope(self.manager, self.unit_id):
            raise ValidationError(
                {"manager": "O responsável principal deve estar ativo e atuar no escopo da unidade líder."}
            )
        if self.product_manager_id and not _user_acts_in_scope(self.product_manager, self.unit_id):
            raise ValidationError(
                {
                    "product_manager": "O gestor de produto deve estar ativo e atuar no escopo da unidade líder."
                }
            )
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only("code", "unit_id").first()
            if previous and previous.code != self.code:
                raise ValidationError({"code": "O código do projeto é imutável."})
            if previous and previous.unit_id != self.unit_id:
                raise ValidationError({"unit": "A unidade líder do projeto é imutável."})
            if (
                self.planned_start
                and self.planned_end
                and self.tasks.filter(
                    Q(start_date__lt=self.planned_start)
                    | Q(start_date__gt=self.planned_end)
                    | Q(due_date__lt=self.planned_start)
                    | Q(due_date__gt=self.planned_end)
                ).exists()
            ):
                raise ValidationError("O novo período deixaria tarefas fora das datas planejadas do projeto.")
            if (
                self.status in TERMINAL_PROJECT_STATUSES
                and self.tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
            ):
                raise ValidationError(
                    {"status": "Encerre ou desvincule todas as tarefas abertas antes do projeto."}
                )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        creating = self._state.adding
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)
        if creating:
            Task.objects.create(
                project=self, unit=self.unit, title="Entrega principal", structure_type="PACKAGE",
                assignee=self.manager, created_by=self.created_by, updated_by=self.updated_by,
                status="DONE" if self.status == "COMPLETED" else "CANCELLED" if self.status == "CANCELLED" else "TODO",
                closed_at=self.completed_at or timezone.now() if self.status in TERMINAL_PROJECT_STATUSES else None,
            )

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Projetos não podem ser excluídos; encerre o ciclo de vida.")

    @property
    def progress_percent(self) -> int:
        tasks = self.tasks.filter(structure_type=TaskStructure.ACTIVITY, children__isnull=True).exclude(
            status=TaskStatus.CANCELLED
        )
        total = tasks.count()
        if not total:
            return 100 if self.status == ProjectStatus.COMPLETED else 0
        return round(tasks.filter(status=TaskStatus.DONE).count() * 100 / total)

    @property
    def health(self) -> str:
        if self.status in TERMINAL_PROJECT_STATUSES:
            return self.status
        today = timezone.localdate()
        open_tasks = self.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
        if self.planned_end < today or open_tasks.filter(due_date__lt=today).exists():
            return "OVERDUE"
        if open_tasks.filter(status=TaskStatus.BLOCKED).exists() or (
            self.planned_end <= today + timedelta(days=14) and self.progress_percent < 100
        ):
            return "ATTENTION"
        return "ON_TRACK"


class ProjectMember(TimeStampedUUIDModel):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="work_project_memberships",
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_project_memberships",
    )
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="added_work_project_memberships",
    )

    class Meta:
        ordering = ["project", "user__first_name", "user__username"]
        constraints = [models.UniqueConstraint(fields=["project", "user"], name="uniq_work_project_member")]

    def clean(self) -> None:
        if self.user_id and not _user_acts_in_scope(self.user, self.unit_id):
            raise ValidationError({"user": "O membro deve estar ativo e atuar na unidade que representa."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.user_id in {self.project.manager_id, self.project.product_manager_id}:
            raise ValidationError("Altere o responsável no projeto antes de removê-lo da equipe.")
        if (
            self.project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
            .filter(assignee_id=self.user_id)
            .exists()
        ):
            raise ValidationError("Reatribua as tarefas abertas antes de remover o membro.")
        return super().delete(*args, **kwargs)


class Task(TimeStampedUUIDModel):
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="Item pai",
    )
    structure_type = models.CharField(
        "Estrutura", max_length=16, choices=TaskStructure.choices, default=TaskStructure.ACTIVITY
    )
    position = models.PositiveIntegerField("Ordem na hierarquia", default=0)
    board_position = models.PositiveIntegerField(default=0, editable=False)
    acceptance_criteria = models.TextField("Critérios de aceite", blank=True)
    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tasks",
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="work_tasks",
    )
    title = models.CharField(max_length=240)
    description = models.TextField(blank=True)
    priority = models.CharField(
        max_length=12,
        choices=WorkPriority.choices,
        default=WorkPriority.NORMAL,
    )
    status = models.CharField(
        max_length=16,
        choices=TaskStatus.choices,
        default=TaskStatus.TODO,
    )
    kind = models.CharField(max_length=16, choices=TaskKind.choices, default=TaskKind.EXECUTE)
    origin = models.CharField(max_length=16, choices=TaskOrigin.choices, default=TaskOrigin.MANUAL)
    domain = models.CharField(max_length=80, blank=True)
    start_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_work_tasks",
    )
    required_role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="required_work_tasks",
    )
    required_capability = models.ForeignKey(
        Capability,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="required_work_tasks",
    )
    status_note = models.TextField(blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    source_type = models.CharField(max_length=120, blank=True)
    source_object_id = models.CharField(max_length=80, blank=True)
    source_key = models.CharField(max_length=255, unique=True, null=True, blank=True)
    source_url = models.CharField(max_length=500, blank=True)
    source_managed = models.BooleanField(default=False)
    source_snapshot = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_work_tasks",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_work_tasks",
    )

    class Meta:
        ordering = [
            "status",
            models.Case(
                models.When(priority=WorkPriority.URGENT, then=models.Value(0)),
                models.When(priority=WorkPriority.HIGH, then=models.Value(1)),
                models.When(priority=WorkPriority.NORMAL, then=models.Value(2)),
                models.When(priority=WorkPriority.LOW, then=models.Value(3)),
                output_field=models.IntegerField(),
            ),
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
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES

    @property
    def is_overdue(self) -> bool:
        return bool(self.due_date and not self.is_terminal and self.due_date < timezone.localdate())

    @property
    def domain_label(self) -> str:
        return self.source_snapshot.get("domain_label", "") or self.domain

    def _assignee_meets_requirement(self) -> bool:
        if not self.assignee_id:
            return True
        assignments = _scope_assignments(self.assignee, self.unit_id)
        if self.required_role_id:
            return assignments.filter(role_id=self.required_role_id).exists()
        if self.required_capability_id:
            from core.permissions import has_action_capability

            scope = str(self.unit_id) if self.unit_id else ""
            return has_action_capability(
                self.assignee,
                self.required_capability_id,
                "read",
                unit_id=scope,
            )
        return True

    def clean(self, *, dependencies=None) -> None:
        from .project_services import validate_structure

        validate_structure(self, dependencies=dependencies)
        from .scrum_services import validate_backlog_structure

        validate_backlog_structure(self)
        if self.required_role_id and self.required_capability_id:
            raise ValidationError("Selecione um papel ou uma permissão, nunca ambos.")
        if self.required_role_id and not self.required_role.active:
            raise ValidationError({"required_role": "O papel requerido deve estar ativo."})
        if not self.assignee_id and not (self.required_role_id or self.required_capability_id):
            raise ValidationError("Informe um responsável ou uma função requerida.")
        if self.assignee_id and not self.assignee.is_active:
            raise ValidationError({"assignee": "O responsável deve estar ativo."})
        if not self._assignee_meets_requirement():
            raise ValidationError({"assignee": "O responsável não possui a função requerida neste escopo."})
        if self.start_date and self.due_date and self.due_date < self.start_date:
            raise ValidationError({"due_date": "O prazo não pode anteceder a data inicial."})
        if self.project_id:
            allowed_units = {
                self.project.unit_id,
                *self.project.memberships.values_list("unit_id", flat=True),
            }
            if self.unit_id not in allowed_units:
                raise ValidationError(
                    {"unit": "A unidade executora deve estar representada na equipe do projeto."}
                )
            if self.status not in TERMINAL_TASK_STATUSES and self.project.status in TERMINAL_PROJECT_STATUSES:
                raise ValidationError({"project": "Projeto encerrado não pode possuir tarefa aberta."})
            if self.start_date and not (
                self.project.planned_start <= self.start_date <= self.project.planned_end
            ):
                raise ValidationError(
                    {"start_date": "A data inicial deve estar dentro do período do projeto."}
                )
            if self.due_date and not (
                self.project.planned_start <= self.due_date <= self.project.planned_end
            ):
                raise ValidationError({"due_date": "O prazo deve estar dentro do período do projeto."})
            if (
                self.assignee_id
                and self.assignee_id != self.project.manager_id
                and not self.project.memberships.filter(user_id=self.assignee_id).exists()
            ):
                raise ValidationError({"assignee": "O responsável deve integrar a equipe do projeto."})
        if self.source_managed and not self.source_key:
            raise ValidationError({"source_key": "Tarefa gerenciada por módulo exige chave de origem."})
        if self.origin == TaskOrigin.MANUAL and self.source_managed:
            raise ValidationError({"origin": "Tarefa manual não pode ter ciclo de vida externo."})
        if self.status in TERMINAL_TASK_STATUSES and not self.closed_at:
            raise ValidationError({"closed_at": "Tarefa encerrada exige data de encerramento."})
        if self.status not in TERMINAL_TASK_STATUSES and self.closed_at:
            raise ValidationError({"closed_at": "Tarefa aberta não pode ter data de encerramento."})

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        from .hierarchy import resolve_parent, validate_hierarchy
        from .project_services import lock_graph

        lock_graph()
        resolve_parent(self)
        validate_hierarchy(self)
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Tarefas não podem ser excluídas; cancele a tarefa.")


class TaskPoolPolicy(TimeStampedUUIDModel):
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
    )
    required_role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
    )
    required_capability = models.ForeignKey(
        Capability,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="task_pool_policies",
    )
    self_claim_enabled = models.BooleanField(default=False)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="configured_task_pool_policies",
    )

    class Meta:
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
            raise ValidationError("Selecione exatamente um papel ou uma permissão.")
        if self.required_role_id and not self.required_role.active:
            raise ValidationError({"required_role": "O papel da fila deve estar ativo."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class TaskChecklistItem(TimeStampedUUIDModel):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="checklist")
    title = models.CharField(max_length=240)
    position = models.PositiveSmallIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="completed_task_checklist_items",
    )

    class Meta:
        ordering = ["position", "created_at"]
        constraints = [models.UniqueConstraint(fields=["task", "position"], name="uniq_task_check_position")]

    @property
    def completed(self) -> bool:
        return self.completed_at is not None

    def clean(self) -> None:
        if self.task_id and self.task.is_terminal:
            raise ValidationError("O checklist de uma tarefa encerrada é imutável.")
        if bool(self.completed_at) != bool(self.completed_by_id):
            raise ValidationError("Conclusão e autor do checklist devem ser registrados juntos.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.task.is_terminal:
            raise ValidationError("O checklist de uma tarefa encerrada é imutável.")
        return super().delete(*args, **kwargs)


class TaskFollower(TimeStampedUUIDModel):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="followers")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="followed_work_tasks",
    )

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task", "user"], name="uniq_work_task_follower")]


class TaskComment(TimeStampedUUIDModel):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="work_task_comments",
    )
    body = models.TextField()

    class Meta:
        ordering = ["created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Comentários são imutáveis.")
        self.body = self.body.strip()
        if not self.body:
            raise ValidationError({"body": "Escreva o comentário."})
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Comentários pertencem ao histórico e não podem ser excluídos.")


def task_attachment_upload_path(instance: TaskAttachment, filename: str) -> str:
    suffix = Path(filename).suffix.casefold()
    return f"work/tasks/{instance.task_id}/{timezone.localdate():%Y/%m}/{uuid.uuid4()}{suffix}"


class TaskAttachment(TimeStampedUUIDModel):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="attachments")
    comment = models.ForeignKey(
        TaskComment,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attachments",
    )
    file = models.FileField(upload_to=task_attachment_upload_path, max_length=500, blank=True)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_work_task_attachments",
    )
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="removed_work_task_attachments",
    )

    class Meta:
        ordering = ["created_at"]

    @property
    def available(self) -> bool:
        return bool(self.file and not self.removed_at)

    def clean(self) -> None:
        if self.comment_id and self.comment.task_id != self.task_id:
            raise ValidationError({"comment": "O comentário deve pertencer à mesma tarefa."})
        if bool(self.removed_at) != bool(self.removed_by_id):
            raise ValidationError("Retirada e autor da retirada devem ser registrados juntos.")

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Anexos devem ser retirados para preservar seus metadados.")


class TaskActivity(TimeStampedUUIDModel):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="activities")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_task_activities",
    )
    event_type = models.CharField(max_length=40)
    description = models.CharField(max_length=500)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Eventos do histórico são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Eventos do histórico não podem ser excluídas.")


class ProjectActivity(TimeStampedUUIDModel):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="activities")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="work_project_activities",
    )
    event_type = models.CharField(max_length=40)
    description = models.CharField(max_length=500)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Eventos do histórico são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Eventos do histórico não podem ser excluídas.")


class PlanningActionProjectLink(TimeStampedUUIDModel):
    action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="project_links"
    )
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="planning_action_links")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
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
    KeyResult,
    KRContribution,
    OKRCheckIn,
    OKRCycle,
    OKRObjective,
    ProjectChange,
    ProjectCharter,
    ProjectCost,
    ProjectRisk,
    ProjectStakeholder,
    ScheduleBaseline,
    TaskDependency,
)
from .release_models import (  # noqa: E402, F401
    ReleaseDelivery,
    VersionProject,
)
from .scrum_models import BacklogItem, Sprint, SprintItem  # noqa: E402, F401
