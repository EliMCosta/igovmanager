"""Project task policy, shared by persistence and presentation."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

STATUSES = ("TODO", "IN_PROGRESS", "WAITING", "BLOCKED", "DONE", "CANCELLED")
TERMINAL = {"DONE", "CANCELLED"}
ACTIONS = dict(zip(("reopen", "start", "wait", "block", "done", "cancel"), STATUSES, strict=False))
RESTRICTIONS = (
    "require_checklist",
    "require_dependencies",
    "protect_predecessor_reopening",
    "require_milestone_criteria",
)


def default_task_workflow():
    return {
        "transitions": {
            source: {
                target: "reason" if target == "CANCELLED" or source in TERMINAL else "allow"
                for target in STATUSES
                if target != source
            }
            for source in STATUSES
        },
        **dict.fromkeys(RESTRICTIONS, False),
    }


def validate_task_workflow(value):
    valid = isinstance(value, dict) and set(value) == {"transitions", *RESTRICTIONS}
    valid = valid and all(type(value[key]) is bool for key in RESTRICTIONS)
    matrix = value.get("transitions") if isinstance(value, dict) else None
    valid = valid and isinstance(matrix, dict) and set(matrix) == set(STATUSES)
    if valid:
        valid = all(
            isinstance(matrix[source], dict)
            and set(matrix[source]) == set(STATUSES) - {source}
            and all(mode in ("allow", "reason", "deny") for mode in matrix[source].values())
            for source in STATUSES
        )
    if not valid:
        raise ValidationError(
            gettext("Invalid task workflow: provide every transition and all four boolean restrictions.")
        )


def resolve_target(action="", target_status=None):
    if action and target_status:
        raise ValidationError(gettext("Supply either an action or a target status, never both."))
    target = target_status or ACTIONS.get(action)
    if target not in STATUSES:
        raise ValidationError(gettext("Invalid task action."))
    return target


def evaluate_project_transition(
    *, actor, task, target, justification="", dependencies=None, grouped=None, check_reason=True
):
    from .models import ProjectStatus, TaskStructure
    from .permissions import can_manage_task
    from .project_services import dependency_conflicts, is_group, successor_event_executed
    from .services import _require_task_executor, _require_task_planning

    policy = task.project.task_workflow
    validate_task_workflow(policy)
    group = (
        is_group(task)
        if grouped is None
        else task.pk in grouped or task.structure_type == TaskStructure.PACKAGE
    )
    children = task.children.exists() if grouped is None else task.pk in grouped
    if group and not (target == "CANCELLED" and not children):
        raise ValidationError(gettext("The situation of the grouper is calculated by the daughter tasks."))
    if target == task.status:
        raise ValidationError(gettext("The task is already in this status."))
    if task.is_terminal or target == "TODO":
        if not can_manage_task(actor, task):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied(gettext("You can't reopen this task."))
    if target == "CANCELLED":
        if not can_manage_task(actor, task, action="delete"):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied(gettext("You can't cancel this task."))
    elif target != "TODO":
        _require_task_executor(actor, task)
    if task.source_managed and (task.is_terminal or target in TERMINAL or target == "TODO"):
        raise ValidationError(gettext("Change this task in the source module."))
    if target not in TERMINAL and task.project.status in {ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}:
        raise ValidationError(gettext("Unable to reopen closed project task."))
    mode = policy["transitions"][task.status][target]
    if mode == "deny":
        raise ValidationError(gettext("This transition is disabled in the project task workflow."))
    if check_reason and mode == "reason" and not justification.strip():
        raise ValidationError(gettext("A justification is required for this transition."))
    warnings = []

    def restriction(key, message):
        if policy[key]:
            raise ValidationError(message)
        warnings.append(message)

    if task.is_terminal and target not in TERMINAL:
        outgoing = (
            task.outgoing_dependencies.select_related("successor") if dependencies is None else dependencies
        )
        if any(dep.predecessor_id == task.pk and successor_event_executed(dep) for dep in outgoing):
            restriction(
                "protect_predecessor_reopening",
                gettext("Resumption would invalidate a successor already initiated or completed."),
            )
    if (
        target in {"IN_PROGRESS", "WAITING", "BLOCKED", "DONE"}
        and task.project.is_agile
        and not task.assignee_id
    ):
        raise ValidationError(gettext("Assign or claim this task before executing it."))
    if target in {"IN_PROGRESS", "DONE"}:
        if (target == "IN_PROGRESS" or task.status == "TODO") and task.project.status != ProjectStatus.ACTIVE:
            raise ValidationError(gettext("Activate the project before performing the task."))
        _require_task_planning(task)
        action = "start" if target == "IN_PROGRESS" else "done"
        if dependency_conflicts(task, action, dependencies):
            restriction(
                "require_dependencies",
                gettext("Pending dependency: predecessor event or working-day interval not satisfied."),
            )
    if target == "DONE":
        if task.checklist.filter(completed_at__isnull=True).exists():
            restriction("require_checklist", gettext("Complete all items in the checklist."))
        if task.structure_type == TaskStructure.MILESTONE and not task.acceptance_criteria.strip():
            restriction(
                "require_milestone_criteria", gettext("Register the accept criteria for the milestone.")
            )
    return warnings


def transition_options(actor, task, grouped=None, dependencies=None):
    from django.core.exceptions import PermissionDenied

    from .models import TaskStatus

    if not task.project_id:
        return []
    result = []
    for target in STATUSES:
        if target == task.status:
            continue
        reason, warnings = "", []
        try:
            warnings = evaluate_project_transition(
                actor=actor,
                task=task,
                target=target,
                grouped=grouped,
                dependencies=dependencies,
                check_reason=False,
            )
        except (ValidationError, PermissionDenied) as exc:
            reason = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        result.append(
            {
                "target_status": target,
                "label": str(TaskStatus(target).label),
                "allowed": not reason,
                "reason_required": task.project.task_workflow["transitions"][task.status][target] == "reason",
                "reason": reason,
                "warnings": warnings,
            }
        )
    return result
