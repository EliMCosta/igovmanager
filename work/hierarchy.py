"""Project delivery boundaries shared by every task editing path."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from work.models import TaskStructure


def default_delivery(project, actor=None):
    candidates = project.tasks.filter(structure_type="PACKAGE", parent__isnull=True, source_managed=False)
    candidates = candidates.exclude(status="CANCELLED").filter(
        ~Q(status="DONE") | Q(backlog_entry__state="PENDING")
    )
    if actor is not None:
        from .permissions import can_view_task

        candidates = [task for task in candidates if can_view_task(actor, task)]
    else:
        candidates = list(candidates)
    if len(candidates) != 1:
        raise ValidationError({"parent": gettext("Select a project delivery or parent task.")})
    return candidates[0]


def resolve_parent(task, actor=None):
    if (
        task.project_id
        and not task.project.is_agile
        and task.structure_type != TaskStructure.PACKAGE
        and not task.parent_id
        and task._state.adding
    ):
        task.parent = default_delivery(task.project, actor)
    if actor is not None and task.parent_id:
        from .permissions import can_view_task

        if not can_view_task(actor, task.parent):
            raise PermissionDenied(gettext("Restricted group."))


def validate_hierarchy(task):
    from .models import Task

    if task.structure_type != TaskStructure.ACTIVITY and not task.project_id:
        raise ValidationError(gettext("Packages and milestones require a project."))
    if (
        task.project_id
        and not task.project.is_agile
        and task.structure_type != TaskStructure.PACKAGE
        and not task.parent_id
    ):
        raise ValidationError({"parent": gettext("Project tasks and milestones must belong to a delivery.")})
    if task.parent_id:
        parent = task.parent
        if not task.project_id or parent.project_id != task.project_id:
            raise ValidationError({"parent": gettext("The parent task must belong to the same project.")})
        if parent.structure_type == TaskStructure.MILESTONE or parent.source_managed:
            raise ValidationError(
                {"parent": gettext("Milestones and items of external origin cannot group items.")}
            )
        if parent.structure_type == TaskStructure.ACTIVITY and task.structure_type != TaskStructure.ACTIVITY:
            raise ValidationError({"parent": gettext("Tasks group only subtasks.")})
        if task.structure_type == TaskStructure.PACKAGE:
            if parent.structure_type != TaskStructure.PACKAGE or parent.parent_id:
                raise ValidationError({"parent": gettext("Work packages cannot contain other packages.")})
            if task.children.filter(structure_type="PACKAGE").exists():
                raise ValidationError(
                    {"parent": gettext("Moving this delivery would create nested work packages.")}
                )
    seen = {task.pk}
    current = task.parent if task.parent_id else None
    while current:
        if current.pk in seen:
            raise ValidationError(gettext("The hierarchy cannot contain cycles."))
        seen.add(current.pk)
        current = current.parent
    if not task._state.adding:
        if (
            task.structure_type == TaskStructure.ACTIVITY
            and task.children.exclude(structure_type="ACTIVITY").exists()
        ):
            raise ValidationError(gettext("Tasks group only subtasks."))
        if task.structure_type == TaskStructure.MILESTONE and task.children.exists():
            raise ValidationError(gettext("A milestone cannot have children."))
        if task.children.exclude(project_id=task.project_id).exists():
            raise ValidationError(gettext("Do not move a parent task to another project."))
    previous = Task.objects.filter(pk=task.pk).first() if not task._state.adding else None
    if (
        previous
        and previous.structure_type == TaskStructure.PACKAGE
        and previous.parent_id is None
        and previous.project_id
        and not previous.project.is_agile
    ):
        loses_delivery = (
            task.project_id != previous.project_id
            or task.parent_id
            or task.structure_type != TaskStructure.PACKAGE
        )
        if (
            loses_delivery
            and not Task.objects.filter(
                project_id=previous.project_id, structure_type="PACKAGE", parent__isnull=True
            )
            .exclude(pk=task.pk)
            .exists()
        ):
            raise ValidationError(gettext("The project shall keep at least one delivery."))


def structure_role(task, *, activity_ids):
    if task.structure_type == TaskStructure.PACKAGE:
        return "DELIVERY" if task.parent_id is None else "WORK_PACKAGE"
    if task.structure_type == TaskStructure.MILESTONE:
        return "MILESTONE"
    return "SUBTASK" if task.parent_id in activity_ids else "TASK"


STRUCTURE_LABELS = {
    "DELIVERY": gettext_lazy("Delivery/Phase"),
    "WORK_PACKAGE": gettext_lazy("Work package"),
    "TASK": gettext_lazy("Task"),
    "SUBTASK": gettext_lazy("Subtask"),
    "MILESTONE": gettext_lazy("Milestone"),
}
