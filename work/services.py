from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from compliance.services.evidence import inspect_evidence_file
from core.models import (
    BackgroundJob,
    CapabilityCode,
    Notification,
    NotificationSeverity,
    RoleAssignment,
)
from core.permissions import action_capability_candidates, has_action_capability

from .adapters import SourceTaskSpec, apply_source_assignment
from .models import (
    TERMINAL_PROJECT_STATUSES,
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectActivity,
    ProjectMember,
    ProjectStatus,
    Task,
    TaskActivity,
    TaskAttachment,
    TaskChecklistItem,
    TaskComment,
    TaskFollower,
    TaskOrigin,
    TaskPoolPolicy,
    TaskStatus,
)
from .permissions import (
    can_claim_task,
    can_execute_task,
    can_manage_project,
    can_manage_task,
    can_reassign_task,
    can_view_project_detail,
    can_view_task,
    user_meets_task_requirement,
)

MENTION_RE = re.compile(r"(?<![\w@])@([\w.@+-]{1,150})", re.UNICODE)


class TaskClaimConflict(ValidationError):
    """Raised when another worker won a pool claim race."""


@dataclass
class ReconciliationResult:
    created: int = 0
    updated: int = 0
    reopened: int = 0
    closed: int = 0
    failures: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "updated": self.updated,
            "reopened": self.reopened,
            "closed": self.closed,
            "failures": self.failures,
        }


def _scope_value(unit_id) -> str:
    return str(unit_id) if unit_id else ""


def _task_link(task: Task) -> str:
    return reverse("management:task-detail", args=[task.pk])


def _granular_capability_id(capability: str | None) -> str | None:
    if not capability:
        return capability
    resource, action = str(capability).rsplit(".", 1)
    action = {
        "manage": "update",
        "prepare": "update",
        "contribute": "create",
        "monitor": "read",
        "view": "read",
        "retry": "execute",
        "access": "read",
    }.get(action, action)
    return f"{resource}.{action}"


def _notify(
    recipient,
    *,
    key: str,
    title: str,
    message: str,
    link: str,
    severity: str = NotificationSeverity.INFO,
) -> Notification | None:
    if recipient is None or not recipient.is_active:
        return None
    notification, created = Notification.objects.get_or_create(
        dedup_key=key,
        defaults={
            "recipient": recipient,
            "title": title,
            "message": message,
            "link": link,
            "severity": severity,
        },
    )
    if created:
        BackgroundJob.enqueue(
            "notification.email",
            {"notification_id": str(notification.pk)},
            unique_key=f"email:{key}",
        )
    return notification


def _task_activity(
    task: Task,
    actor,
    event_type: str,
    description: str,
    *,
    metadata: dict | None = None,
) -> TaskActivity:
    return TaskActivity.objects.create(
        task=task,
        actor=actor,
        event_type=event_type,
        description=description[:500],
        metadata=metadata or {},
    )


def _project_activity(
    project: Project,
    actor,
    event_type: str,
    description: str,
    *,
    metadata: dict | None = None,
) -> ProjectActivity:
    return ProjectActivity.objects.create(
        project=project,
        actor=actor,
        event_type=event_type,
        description=description[:500],
        metadata=metadata or {},
    )


def _require_task_access(actor, task: Task) -> None:
    if not can_view_task(actor, task):
        raise PermissionDenied("Você não pode acessar esta tarefa.")


def _require_task_editor(actor, task: Task, *, action: str = "update") -> None:
    if task.is_terminal:
        raise ValidationError("Tarefas encerradas são imutáveis.")
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        action,
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui permissão para editar esta tarefa.")
    if task.assignee_id != actor.pk and not can_manage_task(actor, task, action=action):
        raise PermissionDenied("Você não pode alterar esta tarefa.")


def _set_project_products(actor, project, products):
    from core.permissions import scope_queryset
    from governance.models import Product

    products = list(products)
    visible = scope_queryset(Product.objects.all(), actor)
    if any(not visible.filter(pk=product.pk).exists() for product in products):
        raise PermissionDenied("Um produto vinculado está fora do seu escopo.")
    # Preserve links outside the editor's scope instead of silently deleting them.
    project.products.remove(*project.products.filter(pk__in=visible.values("pk")))
    project.products.add(*products)


@transaction.atomic
def create_project(
    *,
    actor,
    code: str,
    title: str,
    description: str,
    manager,
    planned_start,
    planned_end,
    unit=None,
    priority="NORMAL",
    institutional_objective=None,
    approach="TRADITIONAL",
    scrum_enabled=False,
    manager_role="PROJECT_MANAGER",
    product_manager=None,
    products=(),
) -> Project:
    from .project_services import lock_graph

    lock_graph()
    if not has_action_capability(
        actor,
        CapabilityCode.PROJECTS_MANAGE,
        "create",
        unit_id=_scope_value(getattr(unit, "pk", unit)),
    ):
        raise PermissionDenied("Você não pode criar projetos neste escopo.")
    project = Project(
        code=code,
        title=title,
        description=description,
        manager=manager,
        manager_role=manager_role,
        product_manager=product_manager,
        planned_start=planned_start,
        planned_end=planned_end,
        unit=unit,
        priority=priority,
        institutional_objective=institutional_objective,
        approach=approach,
        scrum_enabled=scrum_enabled,
        created_by=actor,
        updated_by=actor,
    )
    project.full_clean()
    project.save()
    _set_project_products(actor, project, products)
    ProjectMember.objects.get_or_create(
        project=project,
        user=manager,
        defaults={"unit": unit, "added_by": actor},
    )
    _project_activity(project, actor, "CREATED", "Projeto criado.")
    return project


@transaction.atomic
def update_project(*, actor, project: Project, **changes) -> Project:
    from .project_services import lock_graph

    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_manage_project(actor, project, action="update"):
        raise PermissionDenied("Você não pode administrar este projeto.")
    controlled = {
        "title",
        "description",
        "manager",
        "manager_role",
        "product_manager",
        "priority",
        "planned_start",
        "planned_end",
        "institutional_objective",
        "approach",
        "scrum_enabled",
    }
    before_manager = project.manager_id
    for field, value in changes.items():
        if field in controlled:
            setattr(project, field, value)
    project.updated_by = actor
    project.full_clean()
    project.save()
    if "products" in changes:
        _set_project_products(actor, project, changes["products"])
    if before_manager != project.manager_id:
        ProjectMember.objects.get_or_create(
            project=project,
            user=project.manager,
            defaults={"unit": project.unit, "added_by": actor},
        )
    _project_activity(project, actor, "UPDATED", "Dados do projeto atualizados.")
    return project


@transaction.atomic
def transition_project(*, actor, project: Project, target_status: str, justification: str = "") -> Project:
    from .project_services import lock_graph

    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_manage_project(actor, project, action="execute"):
        raise PermissionDenied("Você não pode administrar este projeto.")
    if target_status == ProjectStatus.COMPLETED:
        charter = getattr(project, "charter", None)
        if charter and not (charter.acceptance.strip() and charter.lessons_learned.strip()):
            raise ValidationError("Registre o aceite e as lições aprendidas no termo de encerramento.")
        if project.okr_cycles.filter(state="ACTIVE").exists():
            raise ValidationError("Encerre os ciclos OKR ativos antes de concluir o projeto.")
    transitions = {
        ProjectStatus.PLANNED: {ProjectStatus.ACTIVE, ProjectStatus.CANCELLED},
        ProjectStatus.ACTIVE: {
            ProjectStatus.PAUSED,
            ProjectStatus.COMPLETED,
            ProjectStatus.CANCELLED,
        },
        ProjectStatus.PAUSED: {ProjectStatus.ACTIVE, ProjectStatus.CANCELLED},
        ProjectStatus.COMPLETED: set(),
        ProjectStatus.CANCELLED: set(),
    }
    if target_status not in transitions[project.status]:
        raise ValidationError("Transição de projeto inválida.")
    if target_status in {ProjectStatus.CANCELLED, ProjectStatus.PAUSED} and not justification.strip():
        raise ValidationError("Informe a justificativa para esta transição.")
    if target_status in TERMINAL_PROJECT_STATUSES:
        # Empty structural records have no executable work to close separately.
        from .project_services import rollup

        project.tasks.filter(structure_type="PACKAGE", children__isnull=True).exclude(
            status__in=TERMINAL_TASK_STATUSES
        ).update(status="DONE" if target_status == ProjectStatus.COMPLETED else "CANCELLED", closed_at=timezone.now())
        rollup(project)
    if (
        target_status in TERMINAL_PROJECT_STATUSES
        and project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES).exists()
    ):
        raise ValidationError("Encerre todas as tarefas antes de encerrar o projeto.")
    previous = project.status
    project.status = target_status
    project.status_note = justification.strip()
    project.completed_at = timezone.now() if target_status in TERMINAL_PROJECT_STATUSES else None
    project.updated_by = actor
    project.full_clean()
    project.save()
    _project_activity(
        project,
        actor,
        "STATUS_CHANGED",
        f"Situação alterada de {ProjectStatus(previous).label} para {project.get_status_display()}.",
        metadata={"from": previous, "to": target_status, "justification": justification.strip()},
    )
    return project


@transaction.atomic
def add_project_member(*, actor, project: Project, user, unit) -> ProjectMember:
    project = Project.objects.select_for_update().get(pk=project.pk)
    if not can_manage_project(actor, project, action="assign"):
        raise PermissionDenied("Você não pode administrar a equipe deste projeto.")
    member = ProjectMember(project=project, user=user, unit=unit, added_by=actor)
    member.full_clean()
    try:
        member.save()
    except IntegrityError as exc:
        raise ValidationError("Este usuário já integra o projeto.") from exc
    _project_activity(
        project,
        actor,
        "MEMBER_ADDED",
        f"{user.get_username()} foi incluído na equipe.",
        metadata={"user_id": user.pk, "unit_id": str(getattr(unit, "pk", "") or "")},
    )
    return member


@transaction.atomic
def remove_project_member(*, actor, member: ProjectMember) -> None:
    member = ProjectMember.objects.select_for_update().select_related("project", "user").get(pk=member.pk)
    if not can_manage_project(actor, member.project, action="assign"):
        raise PermissionDenied("Você não pode administrar a equipe deste projeto.")
    project = member.project
    username = member.user.get_username()
    member.delete()
    _project_activity(project, actor, "MEMBER_REMOVED", f"{username} foi removido da equipe.")


def _can_create_task_for(actor, *, project, unit, assignee, pooled: bool) -> bool:
    if project and not can_view_project_detail(actor, project):
        return False
    if has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(getattr(unit, "pk", unit)),
    ):
        return True
    return bool(
        not project
        and not pooled
        and assignee
        and assignee.pk == actor.pk
        and has_action_capability(
            actor,
            CapabilityCode.TASKS_MANAGE,
            "create",
            unit_id=_scope_value(getattr(unit, "pk", unit)),
        )
    )


@transaction.atomic
def create_task(
    *,
    actor,
    title: str,
    assignee=None,
    project: Project | None = None,
    unit=None,
    description: str = "",
    priority: str = "NORMAL",
    kind: str = "EXECUTE",
    start_date=None,
    due_date=None,
    required_role=None,
    required_capability=None,
    parent=None,
    structure_type="ACTIVITY",
    position=0,
    acceptance_criteria="",
) -> Task:
    from .project_services import lock_graph

    lock_graph()
    if project:
        project = Project.objects.select_for_update().get(pk=project.pk)
        if project.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError("Não é possível criar tarefas em projeto encerrado.")
        if unit is None:
            unit = project.unit
    pooled = assignee is None
    if not _can_create_task_for(actor, project=project, unit=unit, assignee=assignee, pooled=pooled):
        raise PermissionDenied("Você não pode criar esta tarefa.")
    task = Task(
        project=project,
        unit=unit,
        title=title,
        description=description,
        priority=priority,
        kind=kind,
        start_date=start_date,
        due_date=due_date,
        assignee=assignee,
        required_role=required_role,
        required_capability=required_capability,
        origin=TaskOrigin.MANUAL,
        parent=parent,
        structure_type=structure_type,
        position=position,
        acceptance_criteria=acceptance_criteria,
        created_by=actor,
        updated_by=actor,
    )
    from .hierarchy import resolve_parent

    resolve_parent(task, actor)
    task.full_clean()
    task.save()
    _task_activity(task, actor, "CREATED", "Tarefa criada.")
    if task.structure_type == "ACTIVITY" and assignee and assignee.pk != actor.pk:
        _notify(
            assignee,
            key=f"work:task:{task.pk}:assigned:{task.updated_at.isoformat()}",
            title="Nova tarefa atribuída",
            message=task.title,
            link=_task_link(task),
        )
    return task


@transaction.atomic
def update_task(*, actor, task: Task, **changes) -> Task:
    from .project_services import lock_graph

    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if task.is_terminal and task.structure_type != "PACKAGE":
        raise ValidationError("Tarefas encerradas são imutáveis.")
    if task.source_managed:
        raise ValidationError("Campos desta tarefa são controlados pelo módulo de origem.")
    self_owned = bool(
        task.project_id is None and task.created_by_id == actor.pk and task.assignee_id == actor.pk
    )
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "update",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui permissão para editar esta tarefa.")
    if not self_owned and not can_manage_task(actor, task):
        raise PermissionDenied("Você não pode editar esta tarefa.")
    editable = {
        "project",
        "unit",
        "title",
        "description",
        "priority",
        "kind",
        "start_date",
        "due_date",
        "parent",
        "structure_type",
        "position",
        "acceptance_criteria",
    }
    previous_project_id = task.project_id
    previous_unit_id = task.unit_id
    previous_dates = {field: getattr(task, field) for field in ("start_date", "due_date")}
    for field, value in changes.items():
        if field in editable:
            setattr(task, field, value)
    if (task.project_id, task.unit_id) != (
        previous_project_id,
        previous_unit_id,
    ) and not _can_create_task_for(
        actor,
        project=task.project,
        unit=task.unit,
        assignee=task.assignee,
        pooled=task.assignee_id is None,
    ):
        raise PermissionDenied("Você não pode mover esta tarefa para esse escopo.")
    from .project_services import is_group, rollup

    dates_changed = any(
        field in changes and changes[field] != value for field, value in previous_dates.items()
    )
    if is_group(task) and dates_changed:
        raise ValidationError("Datas de agrupadores são calculadas pelos filhos.")
    if dates_changed and (task.incoming_dependencies.exists() or task.outgoing_dependencies.exists()):
        raise ValidationError("Use a simulação de cronograma para alterar datas conectadas.")
    task.updated_by = actor
    from .hierarchy import resolve_parent

    resolve_parent(task, actor)
    task.full_clean()
    task.save()
    if previous_project_id and previous_project_id != task.project_id:
        rollup(Project.objects.get(pk=previous_project_id))
    _task_activity(task, actor, "UPDATED", "Dados da tarefa atualizados.")
    return task


@transaction.atomic
def assign_task(*, actor, task: Task, assignee) -> Task:
    from .project_services import lock_graph

    lock_graph()
    task = (
        Task.objects.select_for_update(of=("self",))
        .select_related("project", "required_role", "required_capability")
        .get(pk=task.pk)
    )
    if task.is_terminal:
        raise ValidationError("Não é possível atribuir tarefa encerrada.")
    if not can_reassign_task(actor, task):
        raise PermissionDenied("Você não pode atribuir esta tarefa.")
    if assignee is None:
        raise ValidationError("Use a ação de devolução à fila e informe a justificativa.")
    previous = task.assignee
    task.assignee = assignee
    task.claimed_at = None
    task.updated_by = actor
    task.full_clean()
    task.save()
    apply_source_assignment(task=task, assignee=assignee, actor=actor)
    _task_activity(
        task,
        actor,
        "ASSIGNED" if assignee else "UNASSIGNED",
        f"Responsável alterado para {assignee or 'fila de tarefas'}.",
        metadata={
            "from": getattr(previous, "pk", None),
            "to": getattr(assignee, "pk", None),
        },
    )
    if assignee and assignee != previous:
        _notify(
            assignee,
            key=f"work:task:{task.pk}:assigned:{task.updated_at.isoformat()}",
            title="Tarefa atribuída",
            message=task.title,
            link=_task_link(task),
        )
    return task


@transaction.atomic
def claim_task(*, actor, task: Task) -> Task:
    from .project_services import lock_graph

    lock_graph()
    task = (
        Task.objects.select_for_update(of=("self",))
        .select_related("project", "required_role", "required_capability")
        .get(pk=task.pk)
    )
    if task.assignee_id:
        raise TaskClaimConflict("Esta tarefa já foi assumida por outra pessoa.")
    if not can_claim_task(actor, task):
        raise PermissionDenied("Você não pode assumir esta tarefa.")
    if not user_meets_task_requirement(actor, task):
        raise PermissionDenied("Você não possui a função requerida.")
    task.assignee = actor
    task.claimed_at = timezone.now()
    task.updated_by = actor
    task.full_clean()
    task.save()
    apply_source_assignment(task=task, assignee=actor, actor=actor)
    _task_activity(task, actor, "CLAIMED", "Tarefa assumida da fila.")
    return task


@transaction.atomic
def return_task_to_pool(*, actor, task: Task, justification: str) -> Task:
    from .project_services import lock_graph

    lock_graph()
    justification = justification.strip()
    if not justification:
        raise ValidationError("Informe a justificativa da devolução.")
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    if task.is_terminal:
        raise ValidationError("Tarefa encerrada não pode voltar à fila.")
    if not (task.required_role_id or task.required_capability_id):
        raise ValidationError("Esta tarefa não possui função de fila de tarefas registrada.")
    if task.assignee_id != actor.pk and not can_reassign_task(actor, task):
        raise PermissionDenied("Você não pode devolver esta tarefa.")
    from .project_services import guard_execution_reset

    guard_execution_reset(task)
    previous = task.assignee
    task.assignee = None
    task.status = TaskStatus.TODO
    task.status_note = justification
    task.claimed_at = None
    task.closed_at = None
    task.updated_by = actor
    task.full_clean()
    task.save()
    apply_source_assignment(task=task, assignee=None, actor=actor)
    _task_activity(
        task,
        actor,
        "RETURNED_TO_POOL",
        "Tarefa devolvida à fila.",
        metadata={"from": getattr(previous, "pk", None), "justification": justification},
    )
    return task


def _require_task_executor(actor, task: Task) -> None:
    if not can_execute_task(actor, task):
        raise PermissionDenied("Somente o responsável atual ou o gestor do projeto pode executar esta ação.")


def _require_task_planning(task: Task) -> None:
    if not task.project_id or task.project.legacy_unplanned:
        return
    started = task.status in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING}
    if task.status == TaskStatus.BLOCKED:
        latest = (
            task.activities.filter(
                event_type="STATUS_CHANGED",
                metadata__to__in=[TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING],
            )
            .order_by("-created_at")
            .first()
        )
        started = latest is not None and latest.metadata["to"] != TaskStatus.TODO
    if not started:
        from governance.services.pdca import require_project

        if task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError("Ative o projeto antes de executar a tarefa.")
        require_project(task.project)


def prepare_task_transition(*, actor, task, action, justification="", dependencies=None, grouped=None):
    """Validate and change an in-memory task; persistence belongs to the caller."""
    action = action.strip().casefold()
    justification = justification.strip()
    permission_action = {
        "start": "execute",
        "wait": "execute",
        "block": "execute",
        "done": "execute",
        "cancel": "delete",
        "reopen": "update",
    }.get(action)
    if permission_action is None or not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        permission_action,
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui a permissão para esta ação da tarefa.")
    from .project_services import guard_transition

    guard_transition(task, action, dependencies=dependencies, grouped=grouped)
    from .project_services import execution_not_started, execution_start

    cycle_start = execution_start(task)
    cycle_unstarted = execution_not_started(task)
    if action in {"start", "done"}:
        from governance.models import GovernanceRisk, RiskTreatmentAction
        from governance.services.institutional_risks import require_treatment

        link = RiskTreatmentAction.objects.filter(task=task).select_related("risk").first()
        if link:
            require_treatment(GovernanceRisk.objects.select_for_update().get(pk=link.risk_id))

    if action == "start":
        _require_task_executor(actor, task)
        if task.project_id and task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError("Ative o projeto antes de iniciar a tarefa.")
        if task.status not in {TaskStatus.TODO, TaskStatus.WAITING, TaskStatus.BLOCKED}:
            raise ValidationError("Somente tarefas pendentes podem ser iniciadas ou retomadas.")
        _require_task_planning(task)
        task.status = TaskStatus.IN_PROGRESS
        task.status_note = ""
    elif action == "wait":
        _require_task_executor(actor, task)
        if task.status != TaskStatus.IN_PROGRESS:
            raise ValidationError("Somente tarefa em andamento pode ficar aguardando.")
        if not justification:
            raise ValidationError("Informe o motivo da espera.")
        task.status = TaskStatus.WAITING
        task.status_note = justification
    elif action == "block":
        _require_task_executor(actor, task)
        if task.status not in {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING}:
            raise ValidationError("Esta tarefa não pode ser bloqueada.")
        if not justification:
            raise ValidationError("Informe o impedimento.")
        task.status = TaskStatus.BLOCKED
        task.status_note = justification
    elif action == "done":
        _require_task_executor(actor, task)
        if task.source_managed:
            raise ValidationError("Conclua esta tarefa no módulo de origem.")
        if task.project_id and task.status == TaskStatus.TODO and task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError("Ative o projeto antes de executar a tarefa.")
        if task.status not in {
            TaskStatus.IN_PROGRESS,
            TaskStatus.WAITING,
            TaskStatus.BLOCKED,
            TaskStatus.TODO,
        }:
            raise ValidationError("Esta tarefa não pode ser concluída.")
        if task.checklist.filter(completed_at__isnull=True).exists():
            raise ValidationError("Conclua todos os itens do checklist.")
        _require_task_planning(task)
        task.status = TaskStatus.DONE
        task.closed_at = timezone.now()
        task.status_note = justification
    elif action == "cancel":
        if not can_manage_task(actor, task, action="delete"):
            raise PermissionDenied("Você não pode cancelar esta tarefa.")
        if task.source_managed:
            raise ValidationError("Cancele esta tarefa no módulo de origem.")
        if task.is_terminal:
            raise ValidationError("A tarefa já está encerrada.")
        if not justification:
            raise ValidationError("Informe o motivo do cancelamento.")
        task.status = TaskStatus.CANCELLED
        task.closed_at = timezone.now()
        task.status_note = justification
    elif action == "reopen":
        if not can_manage_task(actor, task):
            raise PermissionDenied("Você não pode reabrir esta tarefa.")
        if task.source_managed:
            raise ValidationError("A reabertura deve ocorrer no módulo de origem.")
        if not task.is_terminal:
            raise ValidationError("Somente tarefa encerrada pode ser reaberta.")
        if task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError("Não é possível reabrir tarefa de projeto encerrado.")
        if not justification:
            raise ValidationError("Informe o motivo da reabertura.")
        task.status = TaskStatus.TODO
        task.closed_at = None
        task.status_note = justification
    else:
        raise ValidationError("Ação de tarefa inválida.")

    if dependencies is not None:
        task._gantt_execution_unstarted = action == "reopen" or (
            cycle_unstarted and action not in {"start", "done"}
        )
        task._gantt_execution_start = (
            None
            if action == "reopen"
            else cycle_start
            or (timezone.localdate() if cycle_unstarted and action in {"start", "done"} else None)
        )
    task.updated_by = actor
    if dependencies is None:
        task.full_clean()
    else:
        from .project_services import validate_draft_task

        validate_draft_task(task, dependencies)
    return task


@transaction.atomic
def transition_task(*, actor, task: Task, action: str, justification: str = "") -> Task:
    from .project_services import lock_graph

    lock_graph()
    task = Task.objects.select_for_update(of=("self",)).select_related("project").get(pk=task.pk)
    previous = task.status
    action = action.strip().casefold()
    justification = justification.strip()
    prepare_task_transition(actor=actor, task=task, action=action, justification=justification)
    task.save()
    _task_activity(
        task,
        actor,
        "STATUS_CHANGED",
        f"Situação alterada de {TaskStatus(previous).label} para {task.get_status_display()}.",
        metadata={"from": previous, "to": task.status, "justification": justification},
    )
    if task.status == TaskStatus.BLOCKED:
        recipients = {follower.user for follower in task.followers.select_related("user")}
        recipients.update(_task_managers(task))
        for recipient in recipients - {actor}:
            if not can_view_task(recipient, task):
                continue
            _notify(
                recipient,
                key=(f"work:task:{task.pk}:blocked:{task.updated_at.isoformat()}:{recipient.pk}"),
                title="Tarefa bloqueada",
                message=f"{task.title}: {justification}",
                link=_task_link(task),
                severity=NotificationSeverity.WARNING,
            )
    return task


@transaction.atomic
def add_checklist_item(*, actor, task: Task, title: str) -> TaskChecklistItem:
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_editor(actor, task, action="create")
    position = (task.checklist.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    item = TaskChecklistItem(task=task, title=title.strip(), position=position)
    if not item.title:
        raise ValidationError("Informe o item do checklist.")
    item.full_clean()
    item.save()
    _task_activity(task, actor, "CHECKLIST_ADDED", f"Item adicionado: {item.title}")
    return item


@transaction.atomic
def toggle_checklist_item(*, actor, item: TaskChecklistItem) -> TaskChecklistItem:
    item = TaskChecklistItem.objects.select_for_update().select_related("task").get(pk=item.pk)
    _require_task_editor(actor, item.task)
    if item.completed_at:
        item.completed_at = None
        item.completed_by = None
        description = f"Item reaberto: {item.title}"
    else:
        item.completed_at = timezone.now()
        item.completed_by = actor
        description = f"Item concluído: {item.title}"
    item.full_clean()
    item.save()
    _task_activity(item.task, actor, "CHECKLIST_TOGGLED", description)
    return item


@transaction.atomic
def follow_task(*, actor, task: Task, enabled: bool = True) -> None:
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_access(actor, task)
    if enabled:
        TaskFollower.objects.get_or_create(task=task, user=actor)
    else:
        TaskFollower.objects.filter(task=task, user=actor).delete()


@transaction.atomic
def add_comment(*, actor, task: Task, body: str) -> TaskComment:
    task = Task.objects.select_for_update().get(pk=task.pk)
    _require_task_access(actor, task)
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui permissão para comentar nesta tarefa.")
    comment = TaskComment(task=task, author=actor, body=body)
    comment.save()
    TaskFollower.objects.get_or_create(task=task, user=actor)
    _task_activity(task, actor, "COMMENTED", "Comentário adicionado.")

    usernames = set(MENTION_RE.findall(comment.body))
    mentioned = get_user_model().objects.filter(username__in=usernames, is_active=True)
    mentioned_ids = set()
    for user in mentioned:
        if not can_view_task(user, task):
            continue
        mentioned_ids.add(user.pk)
        _notify(
            user,
            key=f"work:task:{task.pk}:comment:{comment.pk}:mention:{user.pk}",
            title="Você foi mencionado em uma tarefa",
            message=f"{actor.get_username()}: {comment.body[:300]}",
            link=_task_link(task),
        )
    followers = task.followers.select_related("user").exclude(user=actor)
    for follower in followers:
        if follower.user_id in mentioned_ids:
            continue
        if not can_view_task(follower.user, task):
            continue
        _notify(
            follower.user,
            key=f"work:task:{task.pk}:comment:{comment.pk}:follower:{follower.user_id}",
            title="Novo comentário em tarefa acompanhada",
            message=f"{actor.get_username()}: {comment.body[:300]}",
            link=_task_link(task),
        )
    return comment


@transaction.atomic
def add_attachment(*, actor, task: Task, upload, comment: TaskComment | None = None) -> TaskAttachment:
    task = Task.objects.select_for_update().get(pk=task.pk)
    if task.is_terminal:
        raise ValidationError("Anexos de tarefa encerrada são imutáveis.")
    _require_task_access(actor, task)
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "create",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui permissão para anexar arquivos nesta tarefa.")
    if comment and comment.task_id != task.pk:
        raise ValidationError("O comentário não pertence a esta tarefa.")
    if comment is None or (
        comment.author_id != actor.pk and task.assignee_id != actor.pk and not can_manage_task(actor, task)
    ):
        _require_task_editor(actor, task, action="create")
    original_name, size, mime_type, digest = inspect_evidence_file(upload)
    attachment = TaskAttachment(
        task=task,
        comment=comment,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        uploaded_by=actor,
    )
    attachment.full_clean()
    attachment.save()
    _task_activity(task, actor, "ATTACHMENT_ADDED", f"Anexo adicionado: {original_name}")
    return attachment


@transaction.atomic
def remove_attachment(*, actor, attachment: TaskAttachment) -> TaskAttachment:
    from .project_services import lock_graph

    lock_graph()
    attachment = TaskAttachment.objects.select_for_update().select_related("task").get(pk=attachment.pk)
    task = attachment.task
    if task.is_terminal:
        raise ValidationError("Anexos de tarefa encerrada são imutáveis.")
    if attachment.removed_at:
        raise ValidationError("Este anexo já foi retirado.")
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "delete",
        unit_id=_scope_value(task.unit_id),
    ):
        raise PermissionDenied("Você não possui permissão para retirar anexos desta tarefa.")
    if attachment.uploaded_by_id != actor.pk and not can_manage_task(
        actor,
        task,
        action="delete",
    ):
        raise PermissionDenied("Você não pode retirar este anexo.")
    if attachment.okrcheckin_set.exists():
        raise ValidationError("Este anexo é evidência de um check-in e deve ser preservado.")
    storage = attachment.file.storage
    stored_name = attachment.file.name
    attachment.removed_at = timezone.now()
    attachment.removed_by = actor
    attachment.file = ""
    attachment.full_clean()
    attachment.save()
    transaction.on_commit(lambda: storage.delete(stored_name))
    _task_activity(task, actor, "ATTACHMENT_REMOVED", f"Anexo retirado: {attachment.original_name}")
    return attachment


@transaction.atomic
def configure_pool_policy(
    *, actor, unit=None, required_role=None, required_capability=None, self_claim_enabled=False
) -> TaskPoolPolicy:
    if not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "update",
        unit_id=_scope_value(getattr(unit, "pk", unit)),
    ):
        raise PermissionDenied("Você não pode configurar filas de tarefas neste escopo.")
    lookup = {"unit": unit}
    if required_role:
        lookup["required_role"] = required_role
    elif required_capability:
        lookup["required_capability"] = required_capability
    else:
        raise ValidationError("Selecione um papel ou uma permissão.")
    policy, _ = TaskPoolPolicy.objects.select_for_update().get_or_create(
        **lookup,
        defaults={"configured_by": actor, "self_claim_enabled": self_claim_enabled},
    )
    policy.self_claim_enabled = self_claim_enabled
    policy.configured_by = actor
    policy.full_clean()
    policy.save()
    return policy


def _source_defaults(spec: SourceTaskSpec) -> dict:
    return {
        "title": spec.title[:240],
        "description": spec.description,
        "unit_id": spec.unit_id,
        "assignee_id": spec.assignee_id,
        "required_role_id": spec.required_role_id,
        "required_capability_id": _granular_capability_id(spec.required_capability_id),
        "priority": spec.priority,
        "kind": spec.kind,
        "origin": spec.origin,
        "domain": spec.domain,
        "due_date": spec.due_date,
        "source_type": spec.source_type,
        "source_object_id": spec.source_object_id,
        "source_url": spec.source_url,
        "source_managed": True,
        "source_snapshot": spec.snapshot,
    }


@transaction.atomic
def upsert_source_task(spec: SourceTaskSpec, *, actor=None) -> tuple[Task, str]:
    from .project_services import lock_graph

    lock_graph()
    if spec.required_role_id and spec.required_capability_id:
        raise ValidationError("A responsabilidade exige papel ou permissão, nunca ambos.")
    if not spec.assignee_id and not (spec.required_role_id or spec.required_capability_id):
        raise ValidationError("A responsabilidade de origem não possui destinatário.")
    task = Task.objects.select_for_update().filter(source_key=spec.source_key).first()
    defaults = _source_defaults(spec)
    if task is None:
        task = Task(source_key=spec.source_key, created_by=actor, updated_by=actor, **defaults)
        task.full_clean()
        task.save()
        _task_activity(task, actor, "SOURCE_CREATED", "Tarefa materializada pelo módulo de origem.")
        return task, "created"
    was_terminal = task.is_terminal
    same_open_pool = bool(
        not was_terminal
        and spec.assignee_id is None
        and (spec.required_role_id or spec.required_capability_id)
        and task.required_role_id == spec.required_role_id
        and task.required_capability_id == defaults["required_capability_id"]
        and task.kind == spec.kind
        and str(task.unit_id or "") == str(spec.unit_id or "")
    )
    if same_open_pool:
        # A origem controla o requisito funcional; a captura do pool é estado local.
        defaults["assignee_id"] = task.assignee_id
    previous_responsibility = (
        task.assignee_id,
        task.required_role_id,
        task.required_capability_id,
        task.kind,
    )
    changed = False
    for field, value in defaults.items():
        current = getattr(task, field)
        same_value = current == value
        if field.endswith("_id") and current is not None and value is not None:
            same_value = str(current) == str(value)
        if not same_value:
            setattr(task, field, value)
            changed = True
    current_responsibility = (
        task.assignee_id,
        task.required_role_id,
        task.required_capability_id,
        task.kind,
    )
    responsibility_changed = current_responsibility != previous_responsibility
    if was_terminal or responsibility_changed:
        from .project_services import guard_execution_reset

        guard_execution_reset(task)
        task.status = TaskStatus.TODO
        task.closed_at = None
        task.status_note = ""
        task.claimed_at = None
        changed = True
    if not changed:
        return task, "unchanged"
    task.updated_by = actor
    task.full_clean()
    task.save()
    if was_terminal:
        _task_activity(task, actor, "SOURCE_REOPENED", "Responsabilidade reaberta na origem.")
        return task, "reopened"
    if responsibility_changed:
        _task_activity(
            task,
            actor,
            "SOURCE_REASSIGNED",
            "Responsabilidade seguinte sincronizada pelo módulo de origem.",
        )
        return task, "updated"
    _task_activity(task, actor, "SOURCE_UPDATED", "Tarefa sincronizada com o módulo de origem.")
    return task, "updated"


@transaction.atomic
def close_source_task(*, source_key: str, cancelled: bool = False, actor=None) -> bool:
    from .project_services import lock_graph

    lock_graph()
    task = Task.objects.select_for_update().filter(source_key=source_key).first()
    if task is None or task.is_terminal:
        return False
    previous = task.status
    task.status = TaskStatus.CANCELLED if cancelled else TaskStatus.DONE
    task.closed_at = timezone.now()
    task.status_note = "Encerrada pelo módulo de origem."
    task.updated_by = actor
    task.full_clean()
    task.save()
    _task_activity(
        task, actor, "SOURCE_CLOSED", task.status_note, metadata={"from": previous, "to": task.status}
    )
    return True


def _task_managers(task: Task) -> Iterable:
    if task.project_id:
        if can_manage_task(task.project.manager, task):
            yield task.project.manager
        return
    assignments = RoleAssignment.objects.filter(
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(CapabilityCode.TASKS_MANAGE, "update"),
        user__is_active=True,
    ).select_related("user")
    if task.unit_id:
        assignments = assignments.filter(Q(unit__isnull=True) | Q(unit_id=task.unit_id))
    else:
        assignments = assignments.filter(unit__isnull=True)
    seen = set()
    for assignment in assignments:
        if assignment.user_id not in seen and can_manage_task(assignment.user, task):
            seen.add(assignment.user_id)
            yield assignment.user


def emit_deadline_alerts(*, today=None) -> dict[str, int]:
    today = today or timezone.localdate()
    sent = 0
    tasks = (
        Task.objects.filter(structure_type="ACTIVITY")
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(due_date__in=[today + timedelta(days=3), today, today - timedelta(days=1)])
        .select_related("assignee", "project__manager")
    )
    for task in tasks:
        delta = (task.due_date - today).days
        moment = "D-3" if delta == 3 else "DUE" if delta == 0 else "D+1"
        title = {
            "D-3": "Prazo de tarefa em três dias",
            "DUE": "Prazo de tarefa vence hoje",
            "D+1": "Tarefa em atraso",
        }[moment]
        recipients = (
            [task.assignee]
            if task.assignee_id and can_view_task(task.assignee, task)
            else list(_task_managers(task))
        )
        for recipient in recipients:
            dedup_key = f"work:deadline:{task.pk}:{task.due_date.isoformat()}:{moment}:{recipient.pk}"
            existed = Notification.objects.filter(dedup_key=dedup_key).exists()
            notification = _notify(
                recipient,
                key=dedup_key,
                title=title,
                message=task.title,
                link=_task_link(task),
                severity=(NotificationSeverity.WARNING if moment != "D+1" else NotificationSeverity.CRITICAL),
            )
            sent += int(notification is not None and not existed)
    return {"sent": sent}
