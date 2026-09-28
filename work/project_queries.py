from collections import defaultdict
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils.translation import gettext, gettext_lazy

from .models import (
    KeyResult,
    OKRObjective,
    Task,
    TaskDependency,
    TaskStatus,
    TaskStructure,
    leaf_done_share,
    leaves_done_share,
)
from .permissions import can_manage_project, can_view_task, task_queryset_for_user
from .project_services import require_detail


def checkin_results(project, actor):
    results = KeyResult.objects.filter(
        objective__cycle__project=project, objective__cycle__state="ACTIVE", indicator__isnull=True
    )
    if not can_manage_project(actor, project):
        results = results.filter(Q(owner=actor) | Q(objective__owner=actor))
    return results


def outcomes(project, actor, rows=None):
    require_detail(actor, project)
    if rows is None:
        return project_outcomes([project], actor)[project.pk]
    objectives = OKRObjective.objects.filter(cycle__project=project, cycle__state="ACTIVE").prefetch_related(
        "key_results__checkins"
    )
    return _outcomes(project, rows, list(objectives), actor)


def _outcomes(project, rows, objectives, actor):
    leaves = [
        row
        for row in rows
        if row["type"] == TaskStructure.ACTIVITY
        and not row["group"]
        and row["status"] != TaskStatus.CANCELLED
    ]
    progress_by_objective = [
        [result.progress_for(actor) for result in obj.key_results.all()] for obj in objectives
    ]
    values = [value for progress in progress_by_objective for value in progress]
    measured = sum(value is not None for value in values)
    objective_progress = [
        round(sum(value or 0 for value in progress) / len(progress), 2) if progress else 0
        for progress in progress_by_objective
    ]
    return {
        "execution": round(
            leaves_done_share((row["status"], row["estimated_hours"]) for row in leaves) * 100 / len(leaves)
        )
        if leaves
        else (100 if project.status == "COMPLETED" else 0),
        "okr_progress": float(sum(objective_progress) / len(objectives)) if objectives else None,
        "measurement_coverage": round(measured * 100 / len(values)) if values else 0,
        "dependency_conflict": any(
            row["blocked_by_dependency"] for row in rows if row["status"] != TaskStatus.CANCELLED
        ),
    }


LEAF_TOTALS = (
    "leaf_total",
    "leaf_done",
    "leaf_estimated",
    "leaf_hours",
    "leaf_done_estimated",
    "leaf_done_hours",
)


def _rollup_rows(rows, grouped_ids, children):
    by_id = {row["id"]: row for row in rows}
    for row in reversed(rows):
        nested = [by_id[child] for child in children.get(row["id"], [])]
        leaves = [child for child in nested if child["status"] != "CANCELLED"]
        if row["group"]:
            terminal_empty = (
                row["status"]
                if row["id"] not in grouped_ids and row["status"] in {TaskStatus.DONE, TaskStatus.CANCELLED}
                else None
            )
            row["start"] = min((child["start"] for child in leaves if child["start"]), default=None)
            row["end"] = max((child["end"] for child in leaves if child["end"]), default=None)
            row["status"] = (
                "DONE"
                if leaves and all(child["status"] == "DONE" for child in leaves)
                else "IN_PROGRESS"
                if any(child["status"] != "TODO" for child in leaves)
                else "TODO"
            )
            if nested and not leaves:
                row["status"] = "CANCELLED"
            elif terminal_empty:
                row["status"] = terminal_empty
            row["status_label"] = TaskStatus(row["status"]).label
            for key in LEAF_TOTALS:
                row[key] = sum(child[key] for child in leaves)
        else:
            leaf = int(row["type"] == "ACTIVITY" and row["status"] != "CANCELLED")
            done = int(leaf and row["status"] == "DONE")
            estimated = int(bool(leaf and row["estimated_hours"]))
            row.update(
                leaf_total=leaf,
                leaf_done=done,
                leaf_estimated=estimated,
                leaf_hours=row["estimated_hours"] if estimated else 0.0,
                leaf_done_estimated=estimated * done,
                leaf_done_hours=row["estimated_hours"] if estimated and done else 0.0,
            )
        row["progress"] = (
            round(leaf_done_share(*(row[key] for key in LEAF_TOTALS)) * 100 / row["leaf_total"])
            if row["leaf_total"]
            else int(row["status"] == "DONE") * 100
        )


def project_outcomes(projects, actor):
    """Batch summary facts without constructing editor rows or transition options."""
    from django.core.exceptions import PermissionDenied

    from .permissions import project_queryset_for_user

    projects = {p.pk: p for p in projects}
    if not projects:
        return {}
    allowed = set(
        project_queryset_for_user(actor, detail=True).filter(pk__in=projects).values_list("pk", flat=True)
    )
    if allowed != set(projects):
        raise PermissionDenied("Project detail access is required")
    rows = _summary_rows(projects, actor)
    by_project, objectives = defaultdict(list), defaultdict(list)
    for row in rows:
        by_project[row["project"]].append(row)
    for objective in (
        OKRObjective.objects.filter(cycle__project_id__in=projects, cycle__state="ACTIVE")
        .select_related("cycle")
        .prefetch_related("key_results__checkins")
    ):
        objectives[objective.cycle.project_id].append(objective)
    return {pk: _outcomes(project, by_project[pk], objectives[pk], actor) for pk, project in projects.items()}


def _summary_rows(projects, actor, *, unit_scope=None):
    queryset = task_queryset_for_user(actor, Task.objects.filter(project_id__in=projects))
    if unit_scope is not None:
        queryset = queryset.filter(unit_scope.query("unit_id"))
    from .project_services import dependency_ready

    tasks = list(
        queryset.order_by("position", "pk").values(
            "pk",
            "project_id",
            "parent_id",
            "structure_type",
            "status",
            "start_date",
            "due_date",
            "title",
            "assignee_id",
            "unit_id",
            "priority",
            "board_position",
            "updated_at",
            "estimated_hours",
        )
    )
    visible_ids = {task["pk"] for task in tasks}
    grouped_ids = set(
        Task.objects.filter(project_id__in=projects).exclude(parent=None).values_list("parent_id", flat=True)
    )
    blocked_start, blocked_finish = set(), set()
    for dep in (
        TaskDependency.objects.filter(successor_id__in=visible_ids)
        .select_related("predecessor", "successor__project")
        .prefetch_related("predecessor__activities", "successor__project__calendar_exceptions")
    ):
        if not dependency_ready(dep):
            (blocked_start if dep.dependency_type[1] == "S" else blocked_finish).add(dep.successor_id)
    children = defaultdict(list)
    for task in tasks:
        children[task["parent_id"] if task["parent_id"] in visible_ids else None].append(task)
    rows = []
    stack = list(reversed(children[None]))
    while stack:
        task = stack.pop()
        rows.append(
            {
                "id": str(task["pk"]),
                "project": task["project_id"],
                "type": task["structure_type"],
                "group": task["pk"] in grouped_ids or task["structure_type"] == TaskStructure.PACKAGE,
                "status": task["status"],
                "start": task["start_date"].isoformat() if task["start_date"] else None,
                "end": task["due_date"].isoformat() if task["due_date"] else None,
                "blocked_by_dependency": task["pk"] in blocked_start or task["pk"] in blocked_finish,
                "blocked_start": task["pk"] in blocked_start,
                "blocked_finish": task["pk"] in blocked_finish,
                "parent": str(task["parent_id"]) if task["parent_id"] in visible_ids else None,
                "title": task["title"],
                "assignee": task["assignee_id"],
                "unit": str(task["unit_id"] or ""),
                "priority": task["priority"],
                "board_position": task["board_position"],
                "estimated_hours": float(task["estimated_hours"]) if task["estimated_hours"] else None,
                "version": task["updated_at"].isoformat(),
            }
        )
        stack.extend(reversed(children[task["pk"]]))
    _rollup_rows(
        rows,
        {str(pk) for pk in grouped_ids},
        {str(pk): [str(child["pk"]) for child in items] for pk, items in children.items()},
    )
    return rows


def workspace_outline(project, actor, *, unit_scope=None):
    """Complete scoped rollups and filter facts, without task models or actions."""
    require_detail(actor, project)
    rows = _summary_rows([project.pk], actor, unit_scope=unit_scope)
    return {"tasks": rows, "dependencies": [], "outcomes": outcomes(project, actor, rows)}


def task_structure_label(task, *, activity_ids):
    from .hierarchy import STRUCTURE_LABELS, structure_role

    return str(STRUCTURE_LABELS[structure_role(task, activity_ids=activity_ids)])


def workspace_data(project, actor, *, unit_scope=None, include_capabilities=False, facts=None):
    require_detail(actor, project)
    from .workspace_facts import WorkspaceFacts

    facts = facts or WorkspaceFacts([project])
    queryset = task_queryset_for_user(actor, Task.objects.filter(project=project))
    if unit_scope is not None:
        queryset = queryset.filter(unit_scope.query("unit_id"))
    visible_ids = set(queryset.values_list("pk", flat=True))
    tasks = [task for task in facts.tasks.values() if task.pk in visible_ids]
    project_tasks = [task for task in facts.tasks.values() if task.project_id == project.pk]
    activity_ids = {task.pk for task in project_tasks if task.structure_type == TaskStructure.ACTIVITY}
    grouped_ids = {task.parent_id for task in project_tasks if task.parent_id}
    incoming = [dep for dep in facts.dependencies if dep.successor.project_id == project.pk]
    from .project_services import dependency_ready

    project._prefetched_objects_cache = {
        **getattr(project, "_prefetched_objects_cache", {}),
        "calendar_exceptions": list(project.calendar_exceptions.all()),
    }
    by_successor = {}
    for dep in incoming:
        dep.successor.project = project
        by_successor.setdefault(dep.successor_id, []).append(dep)
    for task in tasks:
        task.project = project
        task._schedule_dependencies = by_successor.get(task.pk, [])

    blocked_start, blocked_finish = set(), set()
    pending_dependencies = {}
    for dep in incoming:
        if not dependency_ready(dep):
            (blocked_start if dep.dependency_type[1] == "S" else blocked_finish).add(dep.successor_id)
            if dep.successor_id in visible_ids:
                visible = can_view_task(actor, dep.predecessor)
                pending_dependencies.setdefault(dep.successor_id, []).append(
                    {
                        "title": dep.predecessor.title,
                        "status": dep.predecessor.get_status_display(),
                        "origin": gettext("conclusion")
                        if dep.dependency_type[0] == "F"
                        else gettext("start"),
                        "target": gettext("start")
                        if dep.dependency_type[1] == "S"
                        else gettext("conclusion"),
                        "lag": dep.lag + (dep.dependency_type == "FS"),
                    }
                    if visible
                    else {"title": gettext_lazy("Restricted task")}
                )
    blocked = blocked_start | blocked_finish
    children = {}
    for task in tasks:
        children.setdefault(task.parent_id if task.parent_id in visible_ids else None, []).append(task)
    rows = []

    def visit(task, depth=0):
        rows.append(
            _task_row(
                task,
                actor,
                depth=depth,
                grouped_ids=grouped_ids,
                activity_ids=activity_ids,
                visible_ids=visible_ids,
                blocked=blocked,
                blocked_start=blocked_start,
                blocked_finish=blocked_finish,
                pending_dependencies=pending_dependencies,
                facts=facts,
                include_capabilities=include_capabilities,
            )
        )
        for child in children.get(task.pk, []):
            visit(child, depth + 1)

    for task in children.get(None, []):
        visit(task)
    _rollup_rows(
        rows,
        {str(pk) for pk in grouped_ids},
        {str(pk): [str(child.pk) for child in items] for pk, items in children.items()},
    )
    dependencies = []
    for dep in incoming:
        if dep.successor_id not in visible_ids:
            continue
        if can_view_task(actor, dep.predecessor):
            dependencies.append(
                {
                    "id": str(dep.pk),
                    "predecessor": str(dep.predecessor_id),
                    "predecessor_title": dep.predecessor.title,
                    "successor": str(dep.successor_id),
                    "successor_title": dep.successor.title,
                    "lag": dep.lag,
                    "dependency_type": dep.dependency_type,
                    "external": dep.predecessor.project_id != project.pk,
                }
            )
    return {
        "project": str(project.pk),
        "approach": project.approach,
        "tasks": rows,
        "dependencies": dependencies,
        "outcomes": outcomes(project, actor, rows),
    }


def cost_totals(project):
    values = project.costs.aggregate(estimated=Sum("estimated"), actual=Sum("actual"))
    return {key: value or Decimal(0) for key, value in values.items()}


def project_scope_rows(project, rows):
    scope_rows = [dict(row) for row in rows if row["type"] == TaskStructure.PACKAGE]
    by_id = {row["id"]: row for row in scope_rows}
    costs = {
        str(item["delivery_id"]): item
        for item in project.costs.filter(delivery_id__in=by_id)
        .values("delivery_id")
        .annotate(estimated=Sum("estimated"), actual=Sum("actual"))
    }
    for row in scope_rows:
        ancestors = []
        parent = by_id.get(row["parent"])
        while parent:
            ancestors.append(parent["id"])
            parent = by_id.get(parent["parent"])
        row["ancestors"] = " ".join(ancestors)
        row["depth"] = len(ancestors)
        row["costs"] = costs.get(row["id"])
    return scope_rows


def _task_row(
    task,
    actor,
    *,
    depth,
    grouped_ids,
    activity_ids,
    visible_ids,
    blocked,
    blocked_start,
    blocked_finish,
    pending_dependencies,
    facts,
    include_capabilities,
):
    from .gantt_services import capabilities
    from .hierarchy import structure_role

    task_capabilities = capabilities(actor, task, grouped_ids, facts=facts)
    structure_label = task_structure_label(task, activity_ids=activity_ids)
    row = {
        "id": str(task.pk),
        "title": task.title,
        "parent": str(task.parent_id) if task.parent_id in visible_ids else None,
        "parent_title": task.parent.title if task.parent_id in visible_ids else "",
        "depth": depth,
        "type": task.structure_type,
        "structure_type": task.structure_type,
        "structure_label": structure_label,
        "structure_role": structure_role(task, activity_ids=activity_ids),
        "group": task.pk in grouped_ids or task.structure_type == TaskStructure.PACKAGE,
        "position": task.position,
        "board_position": task.board_position,
        "status": task.status,
        "status_label": task.get_status_display(),
        "priority": task.priority,
        "assignee": task.assignee_id,
        "assignee_name": task.assignee.get_full_name() or task.assignee.username
        if task.assignee
        else task.unassigned_label,
        "unit": str(task.unit_id) if task.unit_id else "",
        "start": task.start_date.isoformat() if task.start_date else None,
        "end": task.due_date.isoformat() if task.due_date else None,
        "scheduling_mode": task.scheduling_mode,
        "working_duration": task.working_duration,
        "earliest_start": task.earliest_start.isoformat() if task.earliest_start else None,
        "deadline": task.deadline.isoformat() if task.deadline else None,
        "schedule_warnings": task.schedule_warnings,
        "version": task.updated_at.isoformat(),
        "board_actions": task_capabilities["actions"],
        "transitions": task_capabilities["transitions"],
        "can_order": task_capabilities["manage"],
        "source_managed": task.source_managed,
        "source_url": task.source_url,
        "blocked_by_dependency": task.pk in blocked,
        "blocked_start": task.pk in blocked_start,
        "blocked_finish": task.pk in blocked_finish,
        "pending_dependencies": pending_dependencies.get(task.pk, []),
        "acceptance_criteria": task.acceptance_criteria,
        "estimated_hours": float(task.estimated_hours) if task.estimated_hours else None,
    }
    if include_capabilities:
        row["capabilities"] = task_capabilities
    return row


def hydrate_workspace_rows(project, actor, outline, selected):
    """Load display details for the selected rows, retaining full scoped rollups."""
    from uuid import UUID

    from .project_services import dependency_ready
    from .workspace_facts import WorkspaceFacts

    if not selected:
        return []
    visible_ids = {UUID(row["id"]) for row in outline}
    selected_ids = [row["id"] for row in selected]
    facts = WorkspaceFacts([project], task_ids=selected_ids)
    structure = list(Task.objects.filter(project=project).values_list("pk", "parent_id", "structure_type"))
    grouped_ids = {parent for _, parent, _ in structure if parent}
    activity_ids = {pk for pk, _, kind in structure if kind == TaskStructure.ACTIVITY}
    incoming = [
        dep for dep in facts.dependencies if dep.successor_id in {task.pk for task in facts.tasks.values()}
    ]
    blocked_start, blocked_finish = set(), set()
    pending_dependencies = {}
    for dep in incoming:
        if not dependency_ready(dep):
            (blocked_start if dep.dependency_type[1] == "S" else blocked_finish).add(dep.successor_id)
            if dep.successor_id in visible_ids:
                visible = can_view_task(actor, dep.predecessor)
                pending_dependencies.setdefault(dep.successor_id, []).append(
                    {
                        "title": dep.predecessor.title,
                        "status": dep.predecessor.get_status_display(),
                        "origin": gettext("conclusion")
                        if dep.dependency_type[0] == "F"
                        else gettext("start"),
                        "target": gettext("start")
                        if dep.dependency_type[1] == "S"
                        else gettext("conclusion"),
                        "lag": dep.lag + (dep.dependency_type == "FS"),
                    }
                    if visible
                    else {"title": gettext_lazy("Restricted task")}
                )
    blocked = blocked_start | blocked_finish
    result = []
    for summary in selected:
        task = facts.tasks[summary["id"]]
        task._schedule_dependencies = facts.incoming[task.pk]
        row = _task_row(
            task,
            actor,
            depth=len(summary.get("ancestors", "").split()),
            grouped_ids=grouped_ids,
            activity_ids=activity_ids,
            visible_ids=visible_ids,
            blocked=blocked,
            blocked_start=blocked_start,
            blocked_finish=blocked_finish,
            pending_dependencies=pending_dependencies,
            facts=facts,
            include_capabilities=False,
        )
        row.update(summary)
        row["status_label"] = TaskStatus(row["status"]).label
        result.append(row)
    return result
