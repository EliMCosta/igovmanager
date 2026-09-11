"""Project delivery boundaries shared by every task editing path."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q


def default_delivery(project, actor=None):
    candidates = project.tasks.filter(structure_type="PACKAGE", parent__isnull=True, source_managed=False)
    candidates = candidates.exclude(status="CANCELLED").filter(~Q(status="DONE") | Q(backlog_entry__state="PENDING"))
    if actor is not None:
        from .permissions import can_view_task

        candidates = [task for task in candidates if can_view_task(actor, task)]
    else:
        candidates = list(candidates)
    if len(candidates) != 1:
        raise ValidationError({"parent": "Selecione uma entrega ou um agrupador do projeto."})
    return candidates[0]


def resolve_parent(task, actor=None):
    if task.project_id and task.structure_type != "PACKAGE" and not task.parent_id and task._state.adding:
        task.parent = default_delivery(task.project, actor)
    if actor is not None and task.parent_id:
        from .permissions import can_view_task

        if not can_view_task(actor, task.parent):
            raise PermissionDenied("Agrupador restrito.")


def validate_hierarchy(task):
    from .models import Task

    if task.structure_type != "ACTIVITY" and not task.project_id:
        raise ValidationError("Pacotes e marcos exigem um projeto.")
    if task.project_id and task.structure_type != "PACKAGE" and not task.parent_id:
        raise ValidationError({"parent": "Tarefas e marcos do projeto devem pertencer a uma entrega."})
    if task.parent_id:
        parent = task.parent
        if not task.project_id or parent.project_id != task.project_id:
            raise ValidationError({"parent": "O agrupador deve pertencer ao mesmo projeto."})
        if parent.structure_type == "MILESTONE" or parent.source_managed:
            raise ValidationError({"parent": "Marcos e itens de origem externa não podem agrupar itens."})
        if parent.structure_type == "ACTIVITY" and task.structure_type != "ACTIVITY":
            raise ValidationError({"parent": "Tarefas agrupam somente subtarefas."})
        if task.structure_type == "PACKAGE":
            if parent.structure_type != "PACKAGE" or parent.parent_id:
                raise ValidationError({"parent": "Pacotes de trabalho não podem conter outros pacotes."})
            if task.children.filter(structure_type="PACKAGE").exists():
                raise ValidationError({"parent": "Mover esta entrega criaria pacotes de trabalho aninhados."})
    seen = {task.pk}
    current = task.parent if task.parent_id else None
    while current:
        if current.pk in seen:
            raise ValidationError("A hierarquia não pode conter ciclos.")
        seen.add(current.pk)
        current = current.parent
    if not task._state.adding:
        if task.structure_type == "ACTIVITY" and task.children.exclude(structure_type="ACTIVITY").exists():
            raise ValidationError("Tarefas agrupam somente subtarefas.")
        if task.structure_type == "MILESTONE" and task.children.exists():
            raise ValidationError("Um marco não pode possuir filhos.")
        if task.children.exclude(project_id=task.project_id).exists():
            raise ValidationError("Não mova um agrupador para outro projeto.")
    previous = Task.objects.filter(pk=task.pk).first() if not task._state.adding else None
    if previous and previous.structure_type == "PACKAGE" and previous.parent_id is None and previous.project_id:
        loses_delivery = task.project_id != previous.project_id or task.parent_id or task.structure_type != "PACKAGE"
        if loses_delivery and not Task.objects.filter(
            project_id=previous.project_id, structure_type="PACKAGE", parent__isnull=True
        ).exclude(pk=task.pk).exists():
            raise ValidationError("O projeto deve conservar pelo menos uma entrega.")


def structure_role(task, *, activity_ids):
    if task.structure_type == "PACKAGE":
        return "DELIVERY" if task.parent_id is None else "WORK_PACKAGE"
    if task.structure_type == "MILESTONE":
        return "MILESTONE"
    return "SUBTASK" if task.parent_id in activity_ids else "TASK"


STRUCTURE_LABELS = {
    "DELIVERY": "Entrega/Fase", "WORK_PACKAGE": "Pacote de trabalho",
    "TASK": "Tarefa", "SUBTASK": "Subtarefa", "MILESTONE": "Marco",
}
