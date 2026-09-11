"""Shared Scrum rules for HTML and API, serialized with project/task mutations."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .models import BacklogItem, Project, Sprint, SprintItem, Task
from .permissions import can_manage_task, can_view_task
from .project_services import ProjectConflict, lock_graph, record, require_detail, require_manager
from .services import create_task, update_task


def descendant_ids(parents, root):
    children = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    result = set()
    pending = list(children.get(root, []))
    while pending:
        child = pending.pop()
        if child == root or child in result:
            raise ValidationError("A hierarquia não pode conter ciclos.")
        result.add(child)
        pending.extend(children.get(child, []))
    return result


def validate_allocations(project_id, parents, extra_delivery=None):
    allocated = set(
        SprintItem.objects.filter(allocated=True, item__project_id=project_id).values_list(
            "item__delivery_id", flat=True
        )
    )
    if extra_delivery:
        allocated.add(extra_delivery)
    for delivery in allocated:
        if descendant_ids(parents, delivery) & allocated:
            raise ProjectConflict("Uma entrega ancestral ou descendente já está alocada em uma Sprint.")


def validate_backlog_structure(task):
    """Enforce acceptance and allocation rules for every task mutation path."""
    previous = Task.objects.filter(pk=task.pk).first() if not task._state.adding else None
    entry = BacklogItem.objects.filter(delivery_id=task.pk).first()
    if entry and (task.project_id != entry.project_id or task.structure_type != "PACKAGE"):
        raise ValidationError("A entrega deve permanecer como pacote no projeto do Backlog.")
    if previous and previous.project_id and previous.project_id != task.project_id:
        previous_parents = dict(
            Task.objects.filter(project_id=previous.project_id).values_list("pk", "parent_id")
        )
        for accepted in BacklogItem.objects.filter(project_id=previous.project_id, state="DONE"):
            if task.pk in descendant_ids(previous_parents, accepted.delivery_id):
                raise ValidationError("Reabra a entrega do Backlog antes de alterar sua hierarquia.")
    if not task.project_id:
        return
    parents = dict(Task.objects.filter(project_id=task.project_id).values_list("pk", "parent_id"))
    old_parents = parents.copy()
    parents[task.pk] = task.parent_id
    for accepted in BacklogItem.objects.filter(project_id=task.project_id, state="DONE"):
        old_members = descendant_ids(old_parents, accepted.delivery_id)
        new_members = descendant_ids(parents, accepted.delivery_id)
        if old_members != new_members:
            raise ValidationError("Reabra a entrega do Backlog antes de alterar sua hierarquia.")
        if task.pk in new_members and task.status not in {"DONE", "CANCELLED"}:
            raise ValidationError("Reabra o item de Backlog antes de reabrir suas tarefas.")
        if (
            task.pk == accepted.delivery_id
            and previous
            and any(
                getattr(task, field) != getattr(previous, field)
                for field in ("title", "description", "acceptance_criteria")
            )
        ):
            raise ValidationError("Reabra a entrega do Backlog antes de editar seu conteúdo.")
    validate_allocations(task.project_id, parents)


def validate_project_scrum(project):
    if project.scrum_enabled and project.approach != "SCRUM":
        raise ValidationError({"scrum_enabled": "Os recursos Scrum exigem a abordagem Ágil."})
    if project._state.adding:
        return
    previous = Project.objects.get(pk=project.pk)
    if previous.scrum_enabled and project.approach != previous.approach:
        raise ValidationError("Desative os recursos Scrum antes de alterar a abordagem.")
    if project.status in {"COMPLETED", "CANCELLED"} and project.sprints.filter(state="ACTIVE").exists():
        raise ValidationError("Encerre ou cancele a Sprint ativa antes de encerrar o projeto.")
    if not project.scrum_enabled and project.sprints.filter(state="ACTIVE").exists():
        raise ValidationError("Encerre ou cancele a Sprint ativa antes de desativar Scrum.")
    if (
        project.planned_start
        and project.planned_end
        and project.sprints.filter(
            Q(start_date__lt=project.planned_start) | Q(end_date__gt=project.planned_end)
        ).exists()
    ):
        raise ValidationError("O período deixaria Sprints fora do projeto.")


def editable_project(actor, project):
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_detail(actor, project)
    require_manager(actor, project)
    if not project.scrum_enabled or project.approach != "SCRUM":
        raise ValidationError("Habilite os recursos Scrum para editar estes registros.")
    if project.status in {"COMPLETED", "CANCELLED"}:
        raise ValidationError("Projetos encerrados permitem somente consulta.")
    return project


def require_delivery_access(actor, item):
    if not can_view_task(actor, item.delivery):
        raise PermissionDenied("Entrega restrita.")


def next_position(queryset):
    value = queryset.aggregate(value=Max("position"))["value"]
    return 0 if value is None else value + 1


@transaction.atomic
def save_scrum(*, actor, project, kind, values, pk=None):
    project = editable_project(actor, project)
    model, fields = {
        "backlog": (BacklogItem, ("title", "description", "acceptance_criteria")),
        "sprints": (Sprint, ("title", "goal", "start_date", "end_date")),
    }[kind]
    obj = (
        get_object_or_404(model.objects.select_for_update(), project=project, pk=pk)
        if pk
        else model(project=project)
    )
    if pk and kind == "backlog":
        require_delivery_access(actor, obj)
    if pk and (
        (kind == "sprints" and obj.state != "PLANNED") or (kind == "backlog" and obj.state != "PENDING")
    ):
        raise ValidationError("Somente Sprints planejadas e itens pendentes podem ser editados.")
    if kind == "backlog":
        content = {field: values[field] for field in fields if field in values}
        if "title" in content:
            content["title"] = content["title"].strip()
        delivery_id = values.get("delivery_id")
        if pk:
            if delivery_id and delivery_id != obj.delivery_id:
                raise ValidationError("Não é possível substituir a entrega do Backlog.")
            if content:
                obj.delivery = update_task(actor=actor, task=obj.delivery, **content)
        elif delivery_id:
            if content:
                raise ValidationError("Selecione uma entrega existente ou informe uma nova entrega.")
            delivery = get_object_or_404(
                Task.objects.select_for_update(), pk=delivery_id, project=project, structure_type="PACKAGE"
            )
            if not can_view_task(actor, delivery) or not can_manage_task(actor, delivery):
                raise PermissionDenied("Você não pode adicionar esta entrega ao Backlog.")
            if BacklogItem.objects.filter(delivery=delivery).exists():
                raise ProjectConflict("A entrega já pertence ao Backlog.")
            obj.delivery = delivery
        else:
            if not content.get("title"):
                raise ValidationError({"title": "Informe o título da entrega."})
            obj.delivery = create_task(
                actor=actor, project=project, assignee=project.manager, structure_type="PACKAGE", **content
            )
        if not pk:
            obj.position = next_position(project.backlog_items.all())
    else:
        for field in fields:
            if field in values:
                setattr(obj, field, values[field])
        obj.title = obj.title.strip()
    obj.full_clean()
    obj.save()
    record(
        project,
        actor,
        "SCRUM_SAVED",
        "Registro Scrum atualizado." if pk else "Registro Scrum criado.",
        {"kind": kind, "id": str(obj.pk)},
    )
    return obj


def snapshot(entry, outcome):
    entry.allocated = False
    entry.result = {
        "title": entry.item.title,
        "description": entry.item.description,
        "acceptance_criteria": entry.item.acceptance_criteria,
        "state": entry.item.state,
        "outcome": outcome,
        "recorded_at": timezone.now().isoformat(),
    }
    entry.save(update_fields=["allocated", "result", "updated_at"])


def reorder(queryset, obj, direction):
    rows = list(queryset)
    index = next(i for i, row in enumerate(rows) if row.pk == obj.pk)
    target = index + (-1 if direction == "up" else 1)
    if 0 <= target < len(rows):
        rows[index], rows[target] = rows[target], rows[index]
    for position, row in enumerate(rows):
        if row.position != position:
            row.position = position
            row.save(update_fields=["position", "updated_at"])


@transaction.atomic
def scrum_action(
    *, actor, project, operation, item=None, sprint=None, task=None, direction=None, justification="",
    source=None, destination=None, before=None, version=None, destination_parent=None,
):
    project = editable_project(actor, project)
    item = (
        get_object_or_404(BacklogItem.objects.select_for_update(), project=project, pk=item) if item else None
    )
    sprint = (
        get_object_or_404(Sprint.objects.select_for_update(), project=project, pk=sprint) if sprint else None
    )
    if item is not None:
        require_delivery_access(actor, item)
    if operation == "move":
        return move_scrum_card(actor=actor, project=project, item=item, source=source,
                               destination=destination, before=before, version=version)
    if (
        operation
        in {
            "complete",
            "reopen",
            "archive",
            "order_backlog",
            "link_task",
            "unlink_task",
            "allocate",
            "remove",
            "order_sprint",
        }
        and item is None
    ):
        raise ValidationError("Selecione um item do Backlog.")
    if operation in {"start", "close", "cancel", "allocate", "remove", "order_sprint"} and sprint is None:
        raise ValidationError("Selecione uma Sprint.")
    if operation in {"order_backlog", "order_sprint"} and direction not in {"up", "down"}:
        raise ValidationError("Direção inválida.")
    if operation in {"allocate", "remove", "order_sprint"} and sprint.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError("Esta Sprint permite somente consulta.")

    if operation in {"complete", "reopen", "archive"}:
        if operation == "reopen":
            if item.state == "PENDING":
                raise ValidationError("O item já está pendente.")
            item.state = "PENDING"
        else:
            if item.state != "PENDING":
                raise ValidationError("A ação exige um item pendente.")
            if operation == "complete":
                if item.tasks.exclude(status__in=["DONE", "CANCELLED"]).exists():
                    raise ValidationError("Conclua ou cancele as tarefas abertas antes de concluir o item.")
                item.state = "DONE"
            else:
                if item.sprint_entries.filter(allocated=True).exists():
                    raise ValidationError("Remova o item da Sprint antes de arquivá-lo.")
                item.state = "ARCHIVED"
        item.save(update_fields=["state", "updated_at"])
    elif operation == "order_backlog":
        reorder(project.backlog_items.all(), item, direction)
    elif operation in {"link_task", "unlink_task"}:
        task = get_object_or_404(Task.objects.select_for_update(), project=project, pk=task)
        if not can_view_task(actor, task) or not can_manage_task(actor, task):
            raise PermissionDenied("Você não pode vincular esta tarefa.")
        if item.state != "PENDING":
            raise ValidationError("Reabra o item antes de alterar suas tarefas.")
        if task.structure_type != "ACTIVITY" or task.source_managed:
            raise ValidationError("Selecione uma tarefa executável de edição manual.")
        if not can_view_task(actor, item.delivery) or not can_manage_task(actor, item.delivery):
            raise PermissionDenied("Você não pode alterar a hierarquia desta entrega.")
        if operation == "unlink_task" and not item.tasks.filter(pk=task.pk).exists():
            raise ValidationError("A tarefa não pertence a este item.")
        previous_parent = task.parent_id
        if operation == "link_task":
            task.parent = item.delivery
        else:
            if destination_parent is None:
                raise ValidationError("Selecione o agrupador de destino.")
            target = get_object_or_404(Task, project=project, pk=destination_parent)
            if not can_view_task(actor, target) or not can_manage_task(actor, target):
                raise PermissionDenied("Agrupador de destino restrito.")
            parents = dict(project.tasks.values_list("pk", "parent_id"))
            if target.pk in {item.delivery_id, *descendant_ids(parents, item.delivery_id)}:
                raise ValidationError("Selecione um agrupador fora da entrega atual.")
            task.parent = target
        task.updated_by = actor
        task.full_clean()
        task.save(update_fields=["parent", "updated_by", "updated_at"])
        record(
            project,
            actor,
            "TASK_REPARENTED",
            "Hierarquia da tarefa atualizada.",
            {
                "task": str(task.pk),
                "from": str(previous_parent) if previous_parent else None,
                "to": str(task.parent_id) if task.parent_id else None,
            },
        )
    elif operation == "allocate":
        if item.state != "PENDING":
            raise ValidationError("Selecione um item pendente.")
        if item.sprint_entries.filter(allocated=True).exists():
            raise ProjectConflict("O item já está alocado em uma Sprint.")
        parents = dict(project.tasks.values_list("pk", "parent_id"))
        validate_allocations(project.pk, parents, item.delivery_id)
        entry = SprintItem.objects.filter(sprint=sprint, item=item).first() or SprintItem(
            sprint=sprint, item=item
        )
        entry.position = next_position(sprint.items.all())
        entry.allocated = True
        entry.result = {}
        entry.full_clean()
        entry.save()
    elif operation in {"remove", "order_sprint"}:
        entry = get_object_or_404(SprintItem, sprint=sprint, item=item, allocated=True)
        if operation == "remove":
            snapshot(entry, "REMOVED")
        else:
            reorder(sprint.items.filter(allocated=True), entry, direction)
    elif operation in {"start", "close", "cancel"}:
        if operation == "start":
            if sprint.state != "PLANNED":
                raise ProjectConflict("Somente Sprints planejadas podem iniciar.")
            if not sprint.goal.strip():
                raise ValidationError("Informe o objetivo antes de iniciar a Sprint.")
            if project.sprints.filter(state="ACTIVE").exists():
                raise ProjectConflict("Já existe uma Sprint ativa neste projeto.")
            sprint.state = "ACTIVE"
        else:
            if sprint.state not in ({"ACTIVE"} if operation == "close" else {"PLANNED", "ACTIVE"}):
                raise ProjectConflict("Transição de Sprint inválida.")
            if operation == "cancel" and not justification.strip():
                raise ValidationError("Informe a justificativa do cancelamento.")
            for entry in sprint.items.filter(allocated=True).select_related("item"):
                snapshot(entry, "DONE" if entry.item.state == "DONE" else "RETURNED")
            sprint.state = "CLOSED" if operation == "close" else "CANCELLED"
            sprint.closed_at = timezone.now()
            sprint.cancellation_reason = justification.strip() if operation == "cancel" else ""
        sprint.full_clean()
        sprint.save()
    else:
        raise ValidationError("Ação Scrum inválida.")
    record(
        project,
        actor,
        "SCRUM_ACTION",
        {
            "complete": "Item do Backlog concluído.",
            "reopen": "Item do Backlog reaberto.",
            "archive": "Item do Backlog arquivado.",
            "order_backlog": "Backlog de Produto reordenado.",
            "link_task": "Tarefa vinculada ao Backlog.",
            "unlink_task": "Tarefa desvinculada do Backlog.",
            "allocate": "Item adicionado à Sprint.",
            "remove": "Item removido da Sprint.",
            "order_sprint": "Sprint Backlog reordenado.",
            "start": "Sprint iniciada.",
            "close": "Sprint encerrada; pendências devolvidas ao Backlog.",
            "cancel": "Sprint cancelada; pendências devolvidas ao Backlog.",
        }[operation],
        {
            "operation": operation,
            "item": str(item.pk) if item else None,
            "sprint": str(sprint.pk) if sprint else None,
            "task": str(task.pk) if isinstance(task, Task) else None,
            "justification": justification,
        },
    )


def scrum_data(project, actor):
    require_detail(actor, project)
    return {
        "scrum_enabled": project.scrum_enabled,
        "backlog": [
            {
                "id": str(item.pk),
                "delivery_id": str(item.delivery_id),
                "execution_status": item.delivery.status,
                "title": item.title,
                "description": item.description,
                "acceptance_criteria": item.acceptance_criteria,
                "state": item.state,
                "position": item.position,
                "tasks": [
                    {"id": str(t.pk), "title": t.title, "status": t.status}
                    for t in item.tasks.all()
                    if can_view_task(actor, t)
                ],
            }
            for item in project.backlog_items.select_related("delivery")
            if can_view_task(actor, item.delivery)
        ],
        "sprints": [
            {
                "id": str(s.pk),
                "title": s.title,
                "goal": s.goal,
                "start_date": s.start_date,
                "end_date": s.end_date,
                "state": s.state,
                "closed_at": s.closed_at,
                "cancellation_reason": s.cancellation_reason,
                "items": [
                    {
                        "item": str(e.item_id),
                        "position": e.position,
                        "allocated": e.allocated,
                        "result": e.result,
                    }
                    for e in s.items.all()
                    if can_view_task(actor, e.item.delivery)
                ],
            }
            for s in project.sprints.prefetch_related("items__item__delivery")
        ],
    }


def move_scrum_card(*, actor, project, item, source, destination, before, version):
    """Called inside scrum_action's transaction and graph/project locks."""
    from django.utils.dateparse import parse_datetime

    if item is None:
        raise ValidationError("Selecione um item do Backlog.")
    if not can_view_task(actor, item.delivery):
        raise PermissionDenied("Entrega restrita.")
    allocation = item.sprint_entries.select_for_update().filter(allocated=True).select_related("sprint").first()
    current_source = allocation.sprint_id if allocation else None
    try:
        expected_version = parse_datetime(version)
    except (ValueError, TypeError):
        expected_version = None
    if current_source != source or expected_version != (allocation.updated_at if allocation else item.updated_at):
        raise ProjectConflict("A alocação ou a ordem mudou; atualize o quadro.")
    if allocation and allocation.sprint.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError("Esta Sprint permite somente consulta.")
    target = get_object_or_404(Sprint, project=project, pk=destination) if destination else None
    if target and target.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError("Esta Sprint permite somente consulta.")
    if not allocation and item.state != "PENDING":
        raise ValidationError("Selecione um item pendente.")
    if source != destination:
        if allocation:
            scrum_action(actor=actor, project=project, operation="remove", item=item.pk, sprint=source)
        if target:
            scrum_action(actor=actor, project=project, operation="allocate", item=item.pk, sprint=destination)
    if target:
        rows = list(target.items.filter(allocated=True).select_related("item__delivery"))
        moving = next(row for row in rows if row.item_id == item.pk)
    else:
        rows = list(project.backlog_items.filter(state="PENDING").exclude(
            sprint_entries__allocated=True
        ).select_related("delivery"))
        # Removing an accepted item is valid, but it does not return to the available backlog.
        moving = next((row for row in rows if row.pk == item.pk), None)
    rows = [row for row in rows if row != moving]
    if before:
        index = next((i for i, row in enumerate(rows) if (row.item_id if target else row.pk) == before), None)
        if index is None or moving is None:
            raise ValidationError("Posição de destino inválida.")
        reference = rows[index].item if target else rows[index]
        if not can_view_task(actor, reference.delivery):
            raise PermissionDenied("Entrega de destino restrita.")
    else:
        index = len(rows)
    if moving:
        rows.insert(index, moving)
        for position, row in enumerate(rows):
            row.position = position
            row.save(update_fields=["position", "updated_at"])
    record(project, actor, "SCRUM_ACTION", "Entrega movimentada no quadro.", {
        "operation": "move", "item": str(item.pk), "source": str(source) if source else None,
        "destination": str(destination) if destination else None,
        "before": str(before) if before else None,
    })
