"""Project task policy, shared by persistence and presentation."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.translation import gettext, gettext_lazy

STATUSES = ("TODO", "IN_PROGRESS", "WAITING", "BLOCKED", "DONE", "CANCELLED")
TERMINAL = {"DONE", "CANCELLED"}
ACTIONS = dict(zip(("reopen", "start", "wait", "block", "done", "cancel"), STATUSES, strict=False))
ACTION_LABELS = {
    "start": gettext_lazy("Start / resume"),
    "wait": gettext_lazy("Wait"),
    "block": gettext_lazy("Block"),
    "done": gettext_lazy("Finish"),
    "cancel": gettext_lazy("Cancel"),
    "reopen": gettext_lazy("Reopen"),
}
RESTRICTIONS = (
    "require_checklist",
    "require_dependencies",
    "protect_predecessor_reopening",
    "require_milestone_criteria",
)

CHECKLIST_PENDING = gettext_lazy("Complete all items in the checklist.")


def default_task_workflow():
    return {
        "transitions": {
            source: {
                target: "reason"
                if target in {"CANCELLED", "WAITING", "BLOCKED"} or source in TERMINAL
                else "allow"
                for target in STATUSES
                if target != source
            }
            for source in STATUSES
        },
        **dict.fromkeys(RESTRICTIONS, False),
        "require_checklist": True,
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


class _PresentationChecks:
    """Memoize checks only while building one task's display options."""

    def __init__(self):
        self.results = {}

    def run(self, key, callback):
        if key not in self.results:
            try:
                self.results[key] = callback()
            except (ValidationError, PermissionDenied) as exc:
                self.results[key] = exc
        result = self.results[key]
        if isinstance(result, Exception):
            raise result
        return result


def project_inactive_message(actor, project):
    """Why a task of an inactive project cannot run, naming who activates it for anyone else."""
    from core.forms import person_label

    from .permissions import can_manage_project

    if can_manage_project(actor, project):
        return gettext("Activate the project before performing the task.")
    return gettext("The project has not started yet; ask %(name)s to activate it.") % {
        "name": person_label(project.manager)
    }


def evaluate_project_transition(
    *,
    actor,
    task,
    target,
    justification="",
    dependencies=None,
    grouped=None,
    check_reason=True,
    _checks=None,
    _validated=False,
    authorized=False,
):
    from .models import ProjectStatus, TaskStructure
    from .permissions import can_manage_task
    from .project_services import (
        dependency_conflicts,
        is_group,
        pending_dependency_message,
        successor_event_executed,
    )
    from .services import _require_task_executor, _require_task_planning

    policy = task.project.task_workflow
    if not _validated:
        validate_task_workflow(policy)

    def checked(key, callback):
        # ``authorized`` (prepare_task_transition): the actor's own checks give way, the rules below stay.
        if authorized and key in {"manage", "delete", "execute"}:
            return True
        return _checks.run(key, callback) if _checks is not None else callback()

    group = (
        is_group(task)
        if grouped is None
        else task.pk in grouped or task.structure_type == TaskStructure.PACKAGE
    )
    children = task.children.exists() if grouped is None else task.pk in grouped
    if group and not (target == "CANCELLED" and not children):
        raise ValidationError(gettext("The status of a parent task is calculated from its subtasks."))
    if target == task.status:
        raise ValidationError(gettext("The task is already in this status."))
    is_pool = bool(task.required_role_id or task.required_capability_id)
    # The assignee of a process step gives it back to its pool, as they may return any pool task.
    own_return = (
        task.source_type == "governance.processtoken"
        and target == "TODO"
        and not task.is_terminal
        and task.status != "TODO"
        and is_pool
        and task.assignee_id == actor.pk
    )
    if (task.is_terminal or target == "TODO") and not own_return:
        if not checked("manage", lambda: can_manage_task(actor, task)):
            raise PermissionDenied(gettext("You can't reopen this task."))
    if target == "CANCELLED":
        if not checked("delete", lambda: can_manage_task(actor, task, action="delete")):
            raise PermissionDenied(gettext("You can't cancel this task."))
    elif target != "TODO":
        checked("execute", lambda: _require_task_executor(actor, task))
    if task.source_managed and (task.is_terminal or target in TERMINAL or target == "TODO"):
        # A process task is finished here and goes back to its pool from open states (while
        # IN_PROGRESS -> TODO on a non-pool step reaches source_transition_blocker for its
        # manager-reassignment message); the engine settles cancelling and reopening.
        process_move = (
            task.source_type == "governance.processtoken"
            and not task.is_terminal
            and (
                target == "DONE"
                or (
                    target == "TODO" and (task.status == "IN_PROGRESS" or (task.status != "TODO" and is_pool))
                )
            )
        )
        if not process_move:
            raise ValidationError(gettext("Change this task in the source module."))
    from .adapters import source_transition_blocker

    if blocker := source_transition_blocker(task, target, actor, authorized):
        raise ValidationError(blocker)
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
            raise ValidationError(project_inactive_message(actor, task.project))
        checked("planning", lambda: _require_task_planning(task))
        action = "start" if target == "IN_PROGRESS" else "done"
        if dependency_conflicts(task, action, dependencies):
            restriction("require_dependencies", pending_dependency_message(task, action, dependencies))
    if target == "DONE":
        checklist = (
            getattr(task, "_prefetched_objects_cache", {}).get("checklist")
            if (_checks is not None or getattr(task, "_gantt_draft_new", False))
            else None
        )
        incomplete = (
            any(item.completed_at is None and not item.not_applicable_reason for item in checklist)
            if checklist is not None
            else task.checklist.filter(completed_at__isnull=True, not_applicable_reason="").exists()
        )
        if incomplete:
            # Mandatory even for existing projects whose stored policy only warned.
            raise ValidationError(CHECKLIST_PENDING)
        if task.structure_type == TaskStructure.MILESTONE and not task.acceptance_criteria.strip():
            restriction(
                "require_milestone_criteria", gettext("Register the acceptance criteria for the milestone.")
            )
    return warnings


# Outside projects these moves need a reason (work.services.prepare_task_transition).
LOCAL_REASON_ACTIONS = {"wait", "block", "cancel", "reopen"}


def _local_transition_options(actor, task):
    """The moves of a task outside projects, each tried on a copy as transition_task would try it."""
    import copy

    from work.adapters import completion_note_required

    from .models import TaskStatus
    from .services import prepare_task_transition

    result = []
    for action, target in ACTIONS.items():
        if target == task.status:
            continue
        reason = ""
        try:
            # A placeholder reason: whether one is needed is reported apart, in reason_required.
            prepare_task_transition(
                actor=actor, task=copy.copy(task), action=action, justification="-", lock=False
            )
        except (ValidationError, PermissionDenied) as exc:
            reason = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        result.append(
            {
                "target_status": target,
                "label": str(TaskStatus(target).label),
                "allowed": not reason,
                "reason_required": action in LOCAL_REASON_ACTIONS
                or (action == "done" and completion_note_required(task)),
                "reason": reason,
                "warnings": [],
            }
        )
    return result


def completion_readiness(actor, task):
    """Preview the real completion validator without saving or asking for future form input."""
    import copy

    from .services import prepare_task_transition

    try:
        # The confirmation form collects the note; all existing workflow gates still run.
        prepare_task_transition(
            actor=actor, task=copy.copy(task), action="done", justification="-", lock=False
        )
    except (ValidationError, PermissionDenied) as exc:
        return {
            "allowed": False,
            "reason": " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc),
        }
    return {"allowed": True, "reason": ""}


def transition_options(actor, task, grouped=None, dependencies=None, *, facts=None):
    from .models import TaskStatus

    if not task.project_id:
        return _local_transition_options(actor, task)
    checks = _PresentationChecks()
    # Validate once for this display batch; mutation evaluation always validates live policy.
    if facts is None or task.project_id not in facts.validated_policies:
        validate_task_workflow(task.project.task_workflow)
        if facts is not None:
            facts.validated_policies.add(task.project_id)
    if facts is not None:
        dependencies = facts.incoming[task.pk] + facts.outgoing[task.pk]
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
                _checks=checks,
                _validated=True,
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
