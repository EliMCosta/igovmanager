"""Transactional Gantt editing with a read-only, in-memory preview."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date
from functools import cache
from uuid import UUID, uuid5

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    has_action_capability,
    read_capability_snapshot,
    unit_tree_scope,
)

from .adapters import can_plan_source_dates, set_planned_dates, source_editable_fields
from .models import (
    CalendarException,
    Project,
    Task,
    TaskChecklistItem,
    TaskDependency,
    TaskStatus,
    TaskStructure,
    TaskTemplate,
)
from .permissions import (
    assignee_action,
    can_execute_task,
    can_manage_project,
    can_manage_task,
    can_reassign_task,
    can_view_tasks,
    required_capability_action,
)
from .project_queries import task_structure_label, workspace_data
from .project_services import (
    ProjectConflict,
    calculate_rollup,
    calculate_schedule,
    connected_projects,
    defer_rollup,
    deferred_rollup,
    fingerprint,
    lock_graph,
    record,
    require_detail,
    require_manager,
    save_dependency,
    schedule_snapshot,
    validate_dependency,
    validate_draft_task,
    validate_executed_dependency,
)
from .scheduling import FIELDS, annotate_float, applying_schedule, normalize_task
from .services import (
    _require_assignable,
    assign_task,
    create_task,
    prepare_task_transition,
    return_task_to_pool,
    transition_task,
    update_task,
)

SALT = "work.gantt"


def _load(actor, project):
    require_detail(actor, project)
    from .project_configuration import require_project_view

    require_project_view(project, "gantt")
    projects = connected_projects(project)
    tasks = {
        str(task.pk): task
        for task in Task.objects.filter(project__in=projects)
        .prefetch_related("activities", "checklist", "followers", "project__memberships")
        .select_related("project", "parent", "assignee", "required_role", "required_capability", "unit")
    }
    dependencies = {}
    for dep in TaskDependency.objects.filter(successor__project__in=projects):
        dep.predecessor = tasks[str(dep.predecessor_id)]
        dep.successor = tasks[str(dep.successor_id)]
        dependencies[str(dep.pk)] = dep
    return projects, tasks, dependencies


def _version(projects):
    return fingerprint(schedule_snapshot(projects))


def capabilities(actor, task, grouped, *, facts=None):
    group = task.pk in grouped or task.structure_type == TaskStructure.PACKAGE
    edit = can_manage_task(actor, task) and not task.is_terminal and not task.source_managed
    # A source may leave a task's dates to the project's manager (a process step not started yet).
    planned_here = task.source_managed and bool(source_editable_fields(task))
    dates = (
        (can_plan_source_dates(actor, task) if task.source_managed else edit)
        and not group
        and task.status == TaskStatus.TODO
    )
    reason = (
        ""
        if dates
        else (
            gettext("Dates calculated by the child items.")
            if group
            else gettext("Only the project manager plans the dates of a process step.")
            if planned_here
            else gettext("Task controlled by the source module.")
            if task.source_managed
            else gettext("Only uninitiated tasks can be rescheduled.")
            if task.status != TaskStatus.TODO
            else gettext("You are not allowed to reschedule this task.")
        )
    )
    actions = []
    if not group:
        if can_execute_task(actor, task):
            if task.status in {TaskStatus.TODO, TaskStatus.WAITING, TaskStatus.BLOCKED}:
                actions.append("start")
            if task.status == TaskStatus.IN_PROGRESS:
                actions.append("wait")
            if task.status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING}:
                actions.append("block")
            if not task.is_terminal and not task.source_managed:
                actions.append("done")
        if not task.source_managed:
            if task.is_terminal and can_manage_task(actor, task):
                actions.append("reopen")
            elif not task.is_terminal and can_manage_task(actor, task, action="delete"):
                actions.append("cancel")
    from .task_workflow import ACTIONS, transition_options

    transitions = transition_options(actor, task, grouped, facts=facts) if task.pk else []
    if task.project_id and transitions:
        actions = [
            action
            for action, target in ACTIONS.items()
            if any(option["target_status"] == target and option["allowed"] for option in transitions)
        ]
    return {
        "transitions": transitions,
        "manage": can_manage_task(actor, task),
        "execute": can_execute_task(actor, task),
        "cancel": can_manage_task(actor, task, action="delete"),
        "assign": can_reassign_task(actor, task),
        "edit": edit,
        "dates": dates,
        "reason": reason,
        "actions": actions,
        "dependencies": bool(task.project_id and can_manage_project(actor, task.project)),
    }


def _field_payload(item):
    return {
        "key": item.key,
        "label": item.label,
        "type": item.field_type,
        "options": item.option_list,
        "required": item.required,
    }


def editor_data(*, actor, project, facts=None):
    with read_capability_snapshot(actor), unit_tree_scope():
        return _editor_data(actor=actor, project=project, facts=facts)


def _set_assignment_choices(data, project, tasks):
    """Share choices across rows with identical assignment rules."""
    rows = [row for row in data["tasks"] if row["capabilities"]["assign"]]
    team = {project.manager_id, *(member.user_id for member in project.memberships.all())}
    users = list(
        get_user_model()
        .objects.filter(pk__in=team, is_active=True)
        .order_by("first_name", "last_name", "username")
    )
    task_capability = CapabilityCode.TASKS_MANAGE
    required_roles = {row["required_role"] for row in rows if row["required_role"]}
    checks = {(task_capability, "read"), (task_capability, "execute")}
    for row in rows:
        if capability := row["required_capability"]:
            checks.add((capability, "read"))
            checks.add((capability, required_capability_action(capability)))
    codes = {
        code for capability, action in checks for code in action_capability_candidates(capability, action)
    }
    assignments = RoleAssignment.objects.filter(user_id__in=team, role__active=True).filter(
        Q(role__capabilities__code__in=codes) | Q(role_id__in=required_roles)
    )
    grants_by_user = defaultdict(list)
    roles_by_user = defaultdict(set)
    for user_id, role, unit, code in assignments.values_list(
        "user_id", "role_id", "unit_id", "role__capabilities__code"
    ):
        grants_by_user[user_id].append((role, unit, code))
        roles_by_user[user_id].add((role, str(unit or "")))
    grants = {user.pk: CapabilityGrants(user, rows=grants_by_user[user.pk]) for user in users}

    @cache
    def allowed_units(user_id, capability, action):
        return grants[user_id].units(capability, action)

    def permits(user_id, unit, capability, action):
        units = allowed_units(user_id, capability, action)
        return units is None or unit in units

    def choices(unit, action, role=None, capability=None):
        return [
            {"id": user.pk, "label": user.get_full_name() or user.username}
            for user in users
            if permits(user.pk, unit, task_capability, action)
            and (not role or (role, "") in roles_by_user[user.pk] or (role, unit) in roles_by_user[user.pk])
            and (not capability or permits(user.pk, unit, capability, required_capability_action(capability)))
        ]

    project_unit = str(project.unit_id or "")
    units = {project_unit, *(row["unit"] for row in rows)}
    data["users_by_unit"] = {unit: choices(unit, "execute") for unit in units}
    data["users"] = data["users_by_unit"][project_unit]
    groups = {}
    for row in rows:
        action = assignee_action(tasks[row["id"]])
        if action == "execute" and not row["required_role"] and not row["required_capability"]:
            continue
        key = (row["unit"], action, row["required_role"], row["required_capability"])
        if key not in groups:
            groups[key] = len(data["assignment_groups"])
            data["assignment_groups"].append(choices(*key))
        row["assignment_group"] = groups[key]


def _editor_data(*, actor, project, facts=None):
    from .custom_fields import definitions
    from .project_configuration import require_project_view
    from .workspace_facts import WorkspaceFacts

    require_detail(actor, project)
    require_project_view(project, "gantt")
    facts = facts or WorkspaceFacts(connected_projects(project))
    projects = list(facts.projects.values())
    tasks = facts.tasks
    dependencies = {str(dep.pk): dep for dep in facts.dependencies}
    data = workspace_data(project, actor, include_capabilities=True, facts=facts)
    annotate_float(project, data["tasks"], data["dependencies"])
    for row in data["tasks"]:
        task = tasks[row["id"]]
        row["required_role"] = str(task.required_role_id) if task.required_role_id else None
        row["required_capability"] = str(task.required_capability_id) if task.required_capability_id else None
        row["custom_values"] = task.custom_values
        row["template"] = str(task.template_id) if task.template_id else None
    # Editing the connected graph requires the same access as the schedule editor.
    reasons = []
    if project.status in {"COMPLETED", "CANCELLED"}:
        reasons.append(gettext("This project is closed. Its schedule is read-only."))
    if not all(can_manage_project(actor, item) for item in projects):
        reasons.append(
            gettext(
                "Editing requires management access to the complete connected schedule. Ask the project management team."
            )
        )
    if not can_view_tasks(actor, tasks.values()):
        reasons.append(
            gettext(
                "You cannot access every task needed to edit this schedule. Ask the project management team."
            )
        )
    if reasons and project.manager_id:
        from core.forms import person_label

        reasons.append(gettext("Project management: {person}.").format(person=person_label(project.manager)))
    allowed = not reasons
    data.update(
        {
            "version": fingerprint(schedule_snapshot(projects, facts=facts)),
            "can_edit": allowed,
            "can_create": allowed
            and has_action_capability(
                actor, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(project.unit_id or "")
            ),
            "new_task_capabilities": capabilities(
                actor, Task(project=project, unit=project.unit, assignee=actor), set()
            ),
            "dependency_graph": [
                {"predecessor": str(dep.predecessor_id), "successor": str(dep.successor_id)}
                for dep in dependencies.values()
                if dep.successor.project_id != project.pk
            ]
            if allowed
            else [],
            "reason": " ".join(reasons),
            "actor": actor.pk,
            "default_scheduling_mode": project.default_scheduling_mode,
            "start": project.planned_start.isoformat(),
            "end": project.planned_end.isoformat(),
            # The server's day, so the editor and the scheduling engine agree on "today".
            "today": timezone.localdate().isoformat(),
            "users": [],
            "users_by_unit": {},
            "assignment_groups": [],
            "roles": [],
            "capabilities": [],
            "custom_fields": [_field_payload(item) for item in definitions(project)],
            # Active templates for new tasks, plus those the project's tasks already use.
            "task_templates": [
                {
                    "id": str(template.pk),
                    "name": template.name,
                    "active": template.active,
                    "acceptance_criteria": template.acceptance_criteria,
                    "custom_fields": [
                        _field_payload(item) for item in template.task_fields.all() if item.active
                    ],
                }
                for template in TaskTemplate.objects.filter(
                    Q(active=True) | Q(pk__in={task.template_id for task in tasks.values()})
                ).prefetch_related("task_fields")
            ],
        }
    )
    if allowed:
        _set_assignment_choices(data, facts.projects[project.pk], tasks)
        data["roles"] = [
            {"id": str(obj.pk), "label": str(obj)} for obj in AccessRole.objects.filter(active=True)
        ]
        data["capabilities"] = [{"id": str(obj.pk), "label": str(obj)} for obj in Capability.objects.all()]
    return data


def _task_values_by_ref(tasks):
    from .hierarchy import structure_role

    activity_ids = {task.pk for task in tasks.values() if task.structure_type == TaskStructure.ACTIVITY}
    return {
        ref: {
            **_task_values(task),
            "structure_role": structure_role(task, activity_ids=activity_ids),
            "structure_label": task_structure_label(task, activity_ids=activity_ids),
        }
        for ref, task in tasks.items()
    }


def _task_values(task):
    return {
        "title": task.title,
        "start": task.start_date.isoformat() if task.start_date else None,
        "end": task.due_date.isoformat() if task.due_date else None,
        "scheduling_mode": task.scheduling_mode,
        "working_duration": task.working_duration,
        "earliest_start": task.earliest_start.isoformat() if task.earliest_start else None,
        "deadline": task.deadline.isoformat() if task.deadline else None,
        "status": task.status,
        "assignee": task.assignee_id,
        "type": task.structure_type,
        "structure_type": task.structure_type,
        "parent": str(task.parent_id) if task.parent_id else None,
        "required_role": task.required_role_id,
        "required_capability": task.required_capability_id,
        "acceptance_criteria": task.acceptance_criteria,
        "custom_values": task.custom_values,
        "assignee_name": (task.assignee.get_full_name() or task.assignee.username)
        if task.assignee
        else task.unassigned_label,
    }


def _dependency_values(dep, refs):
    return {
        "predecessor": refs[dep.predecessor_id],
        "successor": refs[dep.successor_id],
        "lag": dep.lag,
        "dependency_type": dep.dependency_type,
    }


def _related(model, pk):
    if pk is None:
        return None
    try:
        return model.objects.get(pk=pk)
    except (model.DoesNotExist, ValueError, TypeError, ValidationError) as exc:
        raise ValidationError(gettext("Invalid reference in draft.")) from exc


def _check_dependency(dep, dependencies, grouped):
    validate_dependency(dep, dependencies=dependencies.values(), grouped=grouped)
    if any(
        other.pk != dep.pk
        and other.predecessor_id == dep.predecessor_id
        and other.successor_id == dep.successor_id
        and other.dependency_type == dep.dependency_type
        for other in dependencies.values()
    ):
        raise ValidationError(gettext("This dependency already exists."))
    return validate_executed_dependency(dep) or []


@dataclass
class _Draft:
    """The in-memory schedule an edit preview mutates, one operation at a time."""

    actor: object
    project: Project
    projects: list
    tasks: dict
    dependencies: dict
    refs: dict
    before_deps: dict
    calendars: dict
    calendar_refs: dict
    warnings: list = field(default_factory=list)


def _template(pk):
    template = _related(TaskTemplate, pk)
    if template is not None and not template.active:
        raise ValidationError(gettext("This task template is inactive."))
    return template


def _create_task(draft, op, kind, ref, grouped):
    from .custom_fields import clean_custom_values
    from .hierarchy import default_delivery

    actor, project, tasks, dependencies = draft.actor, draft.project, draft.tasks, draft.dependencies
    if not has_action_capability(
        actor, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(project.unit_id or "")
    ):
        raise PermissionDenied(gettext("You cannot create tasks in this project."))
    if not ref.startswith("new:") or ref in tasks:
        raise ValidationError(gettext("Invalid or duplicate new task reference."))
    parent = _related(Task, op.get("parent"))
    if parent is None and not project.is_agile:
        parent = default_delivery(project, actor)
    if parent and (str(parent.pk) not in tasks or parent.project_id != project.pk):
        raise PermissionDenied(gettext("The parent task is outside the project."))
    if parent:
        parent = tasks[str(parent.pk)]
        if any(d.predecessor_id == parent.pk or d.successor_id == parent.pk for d in dependencies.values()):
            raise ValidationError(gettext("Remove dependencies before adding children."))
    template = _template(op.get("template"))
    # As create_task applies them: the template's defaults, except what the operation gives.
    defaults = template.task_defaults() if template else {}
    if "acceptance_criteria" in op:
        defaults["acceptance_criteria"] = op["acceptance_criteria"]
    task = Task(
        id=uuid5(project.pk, ref),
        project=project,
        unit=project.unit,
        title=op["title"],
        scheduling_mode=op.get("scheduling_mode", project.default_scheduling_mode),
        working_duration=op.get("working_duration"),
        earliest_start=op.get("earliest_start"),
        deadline=op.get("deadline"),
        start_date=op["start"],
        due_date=op["end"],
        structure_type=op["structure_type"],
        parent=parent,
        assignee=_related(get_user_model(), op.get("assignee")),
        required_role=_related(AccessRole, op.get("required_role")),
        required_capability=_related(Capability, op.get("required_capability")),
        template=template,
        **defaults,
        custom_values=clean_custom_values(project, op.get("custom_values"), template=template),
        created_by=actor,
        updated_by=actor,
    )
    normalize_task(task, {"start_date": op["start"], **{k: op[k] for k in FIELDS if k in op}}, creating=True)
    _require_assignable(task)
    validate_draft_task(task, dependencies.values())
    task._state.adding = False
    task._gantt_draft_new = True
    task._prefetched_objects_cache = {
        "activities": [],
        "checklist": [
            TaskChecklistItem(task=task, title=title, position=position)
            for position, title in enumerate(template.checklist_items, start=1)
        ]
        if template
        else [],
    }
    tasks[ref] = task
    draft.refs[task.pk] = ref
    return task


def _edit_dependency(draft, op, kind, ref, grouped):
    project, tasks, dependencies = draft.project, draft.tasks, draft.dependencies
    existing = dependencies.get(ref)
    if existing and existing.successor.project_id != project.pk:
        raise PermissionDenied(gettext("Dependency on another project."))
    if existing and not op.get("justification", "").strip():
        raise ValidationError(gettext("Give the reason for changing the dependency."))
    if kind == "remove_dependency":
        if not existing:
            raise ValidationError(gettext("Dependency not found."))
        del dependencies[ref]
        return None
    left, right = tasks.get(op["predecessor"]), tasks.get(op["successor"])
    if (
        not left
        or not right
        or right.project_id != project.pk
        or (not existing and left.project_id != project.pk)
    ):
        raise PermissionDenied(gettext("Create links between tasks of this project."))
    if (
        existing
        and existing.predecessor.project_id != project.pk
        and (left.pk != existing.predecessor_id or right.pk != existing.successor_id)
    ):
        raise ValidationError(gettext("Keep the endpoints of an external dependency; change only the lag."))
    if not existing and (not ref.startswith("link:") or ref in draft.before_deps):
        raise ValidationError(gettext("Invalid new dependency reference."))
    dep = TaskDependency(
        id=existing.pk if existing else uuid5(project.pk, ref),
        predecessor=left,
        successor=right,
        lag=op["lag"],
        dependency_type=op.get("dependency_type", existing.dependency_type if existing else "FS"),
        created_by=draft.actor,
    )
    draft.warnings.extend(_check_dependency(dep, dependencies, grouped))
    dependencies[ref] = dep
    return None


def _edit_calendar(draft, op, kind, ref, grouped):
    project, calendars, calendar_refs = draft.project, draft.calendars, draft.calendar_refs
    rows = calendars[project.pk]
    current = next((c for c in rows if c.pk == calendar_refs.get(ref)), None)
    if kind == "remove_calendar" and current is None:
        raise ValidationError(gettext("Calendar exception not found."))
    if kind == "calendar" and current is None and not ref.startswith("calendar:"):
        raise ValidationError(gettext("Invalid new calendar exception reference."))
    rows = [c for c in rows if c.pk != calendar_refs.get(ref)]
    if kind == "calendar":
        item = CalendarException(
            id=current.pk if current else uuid5(project.pk, ref),
            project=project,
            date=op["date"],
            working=op["working"],
            label=op["label"],
        )
        if any(c.date == item.date for c in rows):
            raise ValidationError(gettext("A calendar exception already exists for this date."))
        rows.append(item)
        calendar_refs[ref] = item.pk
    calendars[project.pk] = rows
    for owner in draft.projects:
        owner._prefetched_objects_cache = {"calendar_exceptions": calendars[owner.pk]}
    owners = {p.pk: p for p in draft.projects}
    for candidate in draft.tasks.values():
        candidate.project = owners[candidate.project_id]
    return None


def _transition_task(draft, task, op, kind, grouped):
    prepare_task_transition(
        actor=draft.actor,
        task=task,
        action=op.get("action", ""),
        target_status=op.get("target_status"),
        justification=op.get("justification", ""),
        dependencies=list(draft.dependencies.values()),
        grouped=grouped,
    )
    draft.warnings.extend(task.transition_warnings)
    return None


def _reschedule_task(draft, task, op, kind, grouped):
    allowed = capabilities(draft.actor, task, grouped)
    if not allowed["dates"]:
        raise ValidationError(allowed["reason"])
    values = {k: op[k] for k in FIELDS if k in op}
    if task.source_managed and (kind != "dates" or values):
        # Only its dates are the project's: its deadline and scheduling stay its source's.
        raise ValidationError(gettext("Fields of this task are controlled by the source module."))
    if kind == "dates":
        if op["start"] < task.project.planned_start or op["start"] > op["end"]:
            raise ValidationError(gettext("Report ordered dates within the project start boundary."))
        values.update(start_date=op["start"], due_date=op["end"])
    previous_dates = {"start_date": task.start_date, "due_date": task.due_date}
    for name, value in values.items():
        setattr(task, name, value)
    normalize_task(task, values, previous_dates=previous_dates)
    return task


def _update_task(draft, task, op, kind, grouped):
    from .custom_fields import clean_custom_values

    if not capabilities(draft.actor, task, grouped)["edit"]:
        raise ValidationError(gettext("This task does not allow editing data."))
    task.title = op["title"]
    if "custom_values" in op:
        # As update_task stores them on apply: the values sent replace the active ones (the editor
        # sends the project's and the template's), and required ones are enforced at completion.
        task.custom_values = clean_custom_values(
            task.project,
            op["custom_values"],
            template=task.template,
            current=task.custom_values,
            enforce_required=False,
        )
    validate_draft_task(task, draft.dependencies.values())
    return None


def _assign_task(draft, task, op, kind, grouped):
    actor = draft.actor
    pool_task = bool(task.required_role_id or task.required_capability_id)
    if not can_reassign_task(actor, task) and not (
        # Mirrors return_task_to_pool: an assignee may only release a pool task.
        op["assignee"] is None and task.assignee_id == actor.pk and pool_task
    ):
        raise PermissionDenied(gettext("You can't assign this task."))
    if task.is_terminal or task.source_managed:
        raise ValidationError(gettext("This task does not allow changing the person responsible."))
    task.assignee = _related(get_user_model(), op["assignee"])
    if task.assignee is None:
        if not pool_task:
            raise ValidationError(gettext("This task has no task pool role registered."))
        if not op.get("justification", "").strip():
            raise ValidationError(
                gettext("Please state the justification for returning the task to the pool.")
            )
        if task.status != TaskStatus.TODO:
            prepare_task_transition(
                actor=actor,
                task=task,
                target_status=TaskStatus.TODO,
                justification=op["justification"],
                dependencies=list(draft.dependencies.values()),
                grouped=grouped,
                authorized=True,
            )
            draft.warnings.extend(task.transition_warnings)
    _require_assignable(task)
    validate_draft_task(task, draft.dependencies.values())
    return None


TASK_OPERATIONS = {
    "transition": _transition_task,
    "dates": _reschedule_task,
    "scheduling": _reschedule_task,
    "update": _update_task,
    "assign": _assign_task,
}


def _edit_task(draft, op, kind, ref, grouped):
    task = draft.tasks.get(ref)
    if not task or task.project_id != draft.project.pk:
        raise PermissionDenied(gettext("Task out of project or without permission."))
    handler = TASK_OPERATIONS.get(kind)
    return handler(draft, task, op, kind, grouped) if handler else None


# Each handler applies one operation to the draft and returns the task it placed directly, if any.
OPERATIONS = {
    "create": _create_task,
    "dependency": _edit_dependency,
    "remove_dependency": _edit_dependency,
    "calendar": _edit_calendar,
    "remove_calendar": _edit_calendar,
    "recalculate": lambda draft, op, kind, ref, grouped: None,
}
SCHEDULING_OPERATIONS = {
    "create",
    "dates",
    "scheduling",
    "dependency",
    "remove_dependency",
    "calendar",
    "remove_calendar",
    "recalculate",
}


def _recalculate(draft, kind):
    """Reschedule the draft after a scheduling operation; the moved tasks, by reference."""
    ids = {str(t.pk): t for t in draft.tasks.values()}
    schedule, conflicts, schedule_warnings = calculate_schedule(
        projects=draft.projects,
        tasks=ids,
        dependencies=draft.dependencies.values(),
        changes={},
        # An explicit recalculation also moves the remaining work of started tasks.
        status_date=timezone.localdate() if kind == "recalculate" else None,
    )
    draft.warnings.extend(schedule_warnings)
    if conflicts:
        raise ValidationError(conflicts)
    for change in schedule:
        target = ids[change["id"]]
        target.start_date, target.due_date = (
            date.fromisoformat(change["start"]) if change["start"] else None,
            date.fromisoformat(change["end"]) if change["end"] else None,
        )
        validate_draft_task(target, draft.dependencies.values())
    return [{**change, "id": draft.refs[UUID(change["id"])]} for change in schedule]


def _calendar_values(calendars):
    return {
        str(c.pk): {"date": c.date.isoformat(), "working": c.working, "label": c.label}
        for rows in calendars.values()
        for c in rows
    }


def _draft_changes(draft, operations, before, before_calendars):
    tasks, refs, project = draft.tasks, draft.refs, draft.project
    changes = []
    after_values = _task_values_by_ref(tasks)
    for key, task in tasks.items():
        after = after_values[key]
        if before.get(key) != after:
            changes.append(
                {
                    "kind": "task",
                    "id": key,
                    "title": task.display_title,
                    "before": before.get(key),
                    "after": after,
                    "project": str(task.project_id),
                    "indirect": not any(op["ref"] == key for op in operations),
                }
            )
    before_deps = draft.before_deps
    after_deps = {key: _dependency_values(dep, refs) for key, dep in draft.dependencies.items()}
    for key in sorted(before_deps.keys() | after_deps.keys()):
        if before_deps.get(key) != after_deps.get(key):
            changes.append(
                {
                    "kind": "dependency",
                    "id": key,
                    "before": before_deps.get(key),
                    "after": after_deps.get(key),
                    "projects": sorted(
                        {
                            str(tasks[values[field]].project_id)
                            for values in (before_deps.get(key), after_deps.get(key))
                            if values
                            for field in ("predecessor", "successor")
                        }
                    ),
                }
            )
    after_calendars = _calendar_values(draft.calendars)
    calendar_ref_by_id = {str(pk): ref for ref, pk in draft.calendar_refs.items()}
    for key in sorted(before_calendars.keys() | after_calendars.keys()):
        if before_calendars.get(key) != after_calendars.get(key):
            changes.append(
                {
                    "kind": "calendar",
                    "id": calendar_ref_by_id[key],
                    "title": gettext("Calendar exception"),
                    "before": before_calendars.get(key),
                    "after": after_calendars.get(key),
                    "project": str(project.pk),
                }
            )
    return changes


def _preview(*, actor, project, version, operations):
    from .task_workflow import transition_options

    projects, tasks, dependencies = _load(actor, project)
    for item in projects:
        require_manager(actor, item)
    if project.status in {"COMPLETED", "CANCELLED"}:
        raise ValidationError(gettext("Project closed cannot be edited."))
    if not can_view_tasks(actor, tasks.values()):
        raise PermissionDenied(gettext("The schedule contains restricted tasks."))
    if version != fingerprint(
        schedule_snapshot(projects, tasks=tasks.values(), dependencies=dependencies.values())
    ):
        raise ProjectConflict(gettext("The schedule changed; update the page before reviewing the draft."))
    before = _task_values_by_ref(tasks)
    refs = {task.pk: key for key, task in tasks.items()}
    calendars = {p.pk: list(p.calendar_exceptions.all()) for p in projects}
    draft = _Draft(
        actor=actor,
        project=project,
        projects=projects,
        tasks=tasks,
        dependencies=dependencies,
        refs=refs,
        before_deps={key: _dependency_values(dep, refs) for key, dep in dependencies.items()},
        calendars=calendars,
        calendar_refs={str(c.pk): c.pk for rows in calendars.values() for c in rows},
    )
    before_calendars = _calendar_values(calendars)
    steps = []
    for index, op in enumerate(operations):
        try:
            kind, ref = op["type"], op["ref"]
            grouped = {task.parent_id for task in tasks.values() if task.parent_id}
            direct = OPERATIONS.get(kind, _edit_task)(draft, op, kind, ref, grouped)
            # Recalculate after each scheduling operation, preserving ordered status transitions.
            schedule = _recalculate(draft, kind) if kind in SCHEDULING_OPERATIONS else []
            if direct is not None:
                schedule = [c for c in schedule if c["id"] != ref]
                schedule.append(
                    {
                        "id": ref,
                        "start": direct.start_date.isoformat() if direct.start_date else None,
                        "end": direct.due_date.isoformat() if direct.due_date else None,
                    }
                )
            calculate_rollup(list(tasks.values()))
            steps.append(
                {
                    "operation": op,
                    "schedule": schedule,
                    "inputs": {k: getattr(direct, k) for k in FIELDS} if direct else None,
                }
            )
        except ValidationError as exc:
            raise ValidationError(
                [
                    gettext("Operation {value0}: {value1}").format(value0=f"{index + 1}", value1=f"{message}")
                    for message in exc.messages
                ]
            ) from exc
    changes = _draft_changes(draft, operations, before, before_calendars)
    grouped = {task.parent_id for task in tasks.values() if task.parent_id}
    deps_by_task: dict = defaultdict(list)
    for dep in dependencies.values():
        deps_by_task[dep.successor_id].append(dep)
        if dep.predecessor_id != dep.successor_id:
            deps_by_task[dep.predecessor_id].append(dep)
    transitions = {
        ref: transition_options(actor, task, grouped, dependencies=deps_by_task[task.pk])
        for ref, task in tasks.items()
    }
    return changes, steps, projects, list(dict.fromkeys(draft.warnings)), transitions


def simulate_gantt(*, actor, project, version, operations):
    from .gantt_serializers import GanttSimulationSerializer

    payload = GanttSimulationSerializer(data={"version": version, "operations": operations})
    payload.is_valid(raise_exception=True)
    try:
        with read_capability_snapshot(actor):
            changes, _, projects, warnings, transitions = _preview(
                actor=actor, project=project, **payload.validated_data
            )
    except ProjectConflict:
        raise
    except ValidationError as exc:
        return {"changes": [], "conflicts": exc.messages, "token": None, "version": version}
    if not changes and all(op["type"] == "recalculate" for op in payload.validated_data["operations"]):
        # A recalculation that moves nothing proves the schedule current: drop the stale warning,
        # and hand the editor the version without it.
        with transaction.atomic():
            lock_graph()
            current_ids = [p.pk for p in connected_projects(project)]
            current_projects = list(
                Project.objects.select_for_update().filter(pk__in=current_ids).order_by("pk")
            )
            if _version(current_projects) == version:
                Project.objects.filter(pk__in=current_ids).update(schedule_needs_recalculation=False)
                for item in current_projects:
                    item.schedule_needs_recalculation = False
                version = payload.validated_data["version"] = _version(current_projects)
    serialized = GanttSimulationSerializer(payload.validated_data).data
    token = signing.dumps(
        {"actor": actor.pk, "project": str(project.pk), "review": fingerprint(changes), **serialized},
        salt=SALT,
        compress=True,
    )
    return {
        "changes": changes,
        "transitions": transitions,
        "warnings": warnings,
        "conflicts": [],
        "token": token,
        "version": version,
    }


def apply_gantt(*, actor, project, token):
    result = _apply_gantt(actor=actor, project=project, token=token)
    # Built after commit, so the graph and row locks are not held while the editor renders.
    workspace = editor_data(actor=actor, project=project)
    return {**result, "version": workspace["version"], "workspace": workspace}


@transaction.atomic
@applying_schedule()
def _apply_gantt(*, actor, project, token):
    from .gantt_serializers import GanttSimulationSerializer

    lock_graph()
    try:
        payload = signing.loads(token, salt=SALT, max_age=3600)
    except signing.BadSignature as exc:
        raise ProjectConflict(gettext("The revision has expired or is invalid; review again.")) from exc
    if payload["actor"] != actor.pk or payload["project"] != str(project.pk):
        raise PermissionDenied(gettext("This revision belongs to another user or project."))
    projects = connected_projects(project)
    list(Project.objects.select_for_update().filter(pk__in=[p.pk for p in projects]).order_by("pk"))
    list(Task.objects.select_for_update().filter(project__in=projects).order_by("pk"))
    project.refresh_from_db()
    parsed = GanttSimulationSerializer(data=payload)
    parsed.is_valid(raise_exception=True)
    changes, steps, projects, warnings, _ = _preview(actor=actor, project=project, **parsed.validated_data)
    if fingerprint(changes) != payload["review"]:
        raise ProjectConflict(gettext("The impacts have changed; review again before applying."))
    ids = {}

    def task_for(ref):
        return Task.objects.get(pk=ids.get(ref, ref))

    _clear_recalc_kinds = frozenset(
        {
            "create",
            "recalculate",
            "dates",
            "scheduling",
            "dependency",
            "remove_dependency",
            "calendar",
            "remove_calendar",
        }
    )
    project_ids = [p.pk for p in projects]
    needs_recalc_clear = False
    for step in steps:
        op = deepcopy(step["operation"])
        kind, ref = op.pop("type"), op.pop("ref")
        if needs_recalc_clear and kind not in _clear_recalc_kinds:
            Project.objects.filter(pk__in=project_ids).update(schedule_needs_recalculation=False)
            needs_recalc_clear = False
        # Coalesce rollups within each step (matching _preview, which rolls up after every step).
        with deferred_rollup():
            for item in projects:
                defer_rollup(item)
            if kind == "create":
                op["start_date"], op["due_date"] = op.pop("start"), op.pop("end")
                for field, model in (
                    ("assignee", get_user_model()),
                    ("parent", Task),
                    ("required_role", AccessRole),
                    ("required_capability", Capability),
                ):
                    op[field] = _related(model, op.get(field))
                op["template"] = _template(op.get("template"))
                task = create_task(actor=actor, project=project, **op)
                ids[ref] = str(task.pk)
            elif kind == "update":
                update_task(actor=actor, task=task_for(ref), **op)
            elif kind == "assign":
                if op["assignee"] is None:
                    return_task_to_pool(
                        actor=actor, task=task_for(ref), justification=op.get("justification", "")
                    )
                else:
                    assign_task(
                        actor=actor,
                        task=task_for(ref),
                        assignee=_related(get_user_model(), op["assignee"]),
                        reason=op.get("justification", ""),
                    )
            elif kind == "transition":
                transition_task(actor=actor, task=task_for(ref), **op)
            elif kind in {"dependency", "remove_dependency"}:
                dep = (
                    TaskDependency.objects.filter(pk=ids.get(ref, ref)).first()
                    if not ref.startswith("link:") or ref in ids
                    else None
                )
                if kind == "remove_dependency":
                    if dep is None:
                        raise ProjectConflict(
                            gettext("The impacts have changed; review again before applying.")
                        )
                    save_dependency(
                        actor=actor,
                        instance=dep,
                        predecessor=dep.predecessor,
                        successor=dep.successor,
                        remove=True,
                        justification=op["justification"],
                    )
                else:
                    dep = save_dependency(
                        actor=actor,
                        instance=dep,
                        predecessor=task_for(op["predecessor"]),
                        successor=task_for(op["successor"]),
                        lag=op["lag"],
                        dependency_type=op.get("dependency_type"),
                        justification=op.get("justification", ""),
                    )
                    ids[ref] = str(dep.pk)
            elif kind in {"calendar", "remove_calendar"}:
                from .project_services import remove_resource, save_resource

                instance = (
                    CalendarException.objects.filter(pk=ids.get(ref, ref)).first()
                    if ref in ids or not ref.startswith("calendar:")
                    else None
                )
                if kind == "remove_calendar":
                    remove_resource(
                        actor=actor,
                        project=project,
                        kind="calendar",
                        instance=instance,
                        justification=op["justification"],
                    )
                else:
                    reason = op.pop("justification", "")
                    instance = save_resource(
                        actor=actor,
                        project=project,
                        kind="calendar",
                        instance=instance,
                        values=op,
                        justification=reason,
                    )
                    ids[ref] = str(instance.pk)
            if step["inputs"]:
                task = task_for(ref)
                for name, value in step["inputs"].items():
                    setattr(task, name, value)
                task.save()
            for change in step["schedule"]:
                task = task_for(change["id"])
                set_planned_dates(
                    task,
                    date.fromisoformat(change["start"]) if change["start"] else None,
                    date.fromisoformat(change["end"]) if change["end"] else None,
                )
                task.updated_by = actor
                task.full_clean()
                task.save()
        if kind in _clear_recalc_kinds:
            needs_recalc_clear = True
    if needs_recalc_clear:
        Project.objects.filter(pk__in=project_ids).update(schedule_needs_recalculation=False)
    committed_changes = deepcopy(changes)
    for change in committed_changes:
        change["id"] = ids.get(change["id"], change["id"])
        if change["kind"] == "dependency":
            for values in (change["before"], change["after"]):
                if values:
                    for field in ("predecessor", "successor"):
                        values[field] = ids.get(values[field], values[field])
    for item in projects:
        own_changes = [
            change
            for change in committed_changes
            if change.get("project") == str(item.pk) or str(item.pk) in change.get("projects", [])
        ]
        if own_changes:
            record(
                item,
                actor,
                "GANTT_APPLIED",
                gettext_lazy("Gantt edition applied after revision."),
                {"changes": own_changes},
            )
    return {
        "changes": committed_changes,
        "conflicts": [],
        "warnings": warnings,
        "token": None,
        "ids": ids,
    }
