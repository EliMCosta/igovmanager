from decimal import Decimal

from django.db.models import Q, Sum
from django.utils.translation import gettext, gettext_lazy

from .models import KeyResult, OKRObjective, TaskDependency, TaskStatus, TaskStructure
from .permissions import can_manage_project, can_manage_task, can_view_task, task_queryset_for_user
from .project_services import require_detail


def checkin_results(project, actor):
    results = KeyResult.objects.filter(objective__cycle__project=project, objective__cycle__state="ACTIVE")
    if not can_manage_project(actor, project):
        results = results.filter(Q(owner=actor) | Q(objective__owner=actor))
    return results


def outcomes(project, actor, rows=None):
    require_detail(actor, project)
    if rows is None:
        return workspace_data(project, actor)["outcomes"]
    leaves = [
        row
        for row in rows
        if row["type"] == TaskStructure.ACTIVITY
        and not row["group"]
        and row["status"] != TaskStatus.CANCELLED
    ]
    objectives = list(
        OKRObjective.objects.filter(cycle__project=project, cycle__state="ACTIVE").prefetch_related(
            "key_results__checkins"
        )
    )
    results = [result for obj in objectives for result in obj.key_results.all()]
    measured = sum(result.progress is not None for result in results)
    return {
        "execution": round(sum(row["status"] == TaskStatus.DONE for row in leaves) * 100 / len(leaves))
        if leaves
        else (100 if project.status == "COMPLETED" else 0),
        "okr_progress": float(sum(o.progress or 0 for o in objectives) / len(objectives))
        if objectives
        else None,
        "measurement_coverage": round(measured * 100 / len(results)) if results else 0,
        "dependency_conflict": any(
            row["blocked_by_dependency"] for row in rows if row["status"] != TaskStatus.CANCELLED
        ),
    }


def task_structure_label(task, *, activity_ids):
    from .hierarchy import STRUCTURE_LABELS, structure_role

    return str(STRUCTURE_LABELS[structure_role(task, activity_ids=activity_ids)])


def workspace_data(project, actor, *, unit_scope=None):
    require_detail(actor, project)
    queryset = task_queryset_for_user(actor)
    if unit_scope is not None:
        queryset = queryset.filter(unit_scope.query("unit_id"))
    tasks = list(
        queryset.filter(project=project).select_related("parent", "assignee").order_by("position", "pk")
    )
    visible_ids = {t.pk for t in tasks}
    activity_ids = set(
        project.tasks.filter(structure_type=TaskStructure.ACTIVITY).values_list("pk", flat=True)
    )
    grouped_ids = set(project.tasks.exclude(parent=None).values_list("parent_id", flat=True))
    incoming = list(
        TaskDependency.objects.filter(successor__project=project)
        .select_related("predecessor", "successor__project")
        .prefetch_related("predecessor__activities")
    )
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
    from .hierarchy import structure_role

    rows = []

    def visit(task, depth=0):
        from .gantt_services import capabilities

        task_capabilities = capabilities(actor, task, grouped_ids)
        structure_label = task_structure_label(task, activity_ids=activity_ids)
        rows.append(
            {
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
                "can_order": can_manage_task(actor, task),
                "source_managed": task.source_managed,
                "source_url": task.source_url,
                "blocked_by_dependency": task.pk in blocked,
                "blocked_start": task.pk in blocked_start,
                "blocked_finish": task.pk in blocked_finish,
                "pending_dependencies": pending_dependencies.get(task.pk, []),
                "acceptance_criteria": task.acceptance_criteria,
            }
        )
        for child in children.get(task.pk, []):
            visit(child, depth + 1)

    for task in children.get(None, []):
        visit(task)
    by_id = {row["id"]: row for row in rows}
    task_ids = {str(task.pk): task.pk for task in tasks}
    for row in reversed(rows):
        nested = [by_id[str(child.pk)] for child in children.get(task_ids[row["id"]], [])]
        leaves = [child for child in nested if child["status"] != "CANCELLED"]
        if row["group"]:
            terminal_empty = (
                row["status"]
                if task_ids[row["id"]] not in grouped_ids
                and row["status"] in {TaskStatus.DONE, TaskStatus.CANCELLED}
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
            row["leaf_total"] = sum(child["leaf_total"] for child in leaves)
            row["leaf_done"] = sum(child["leaf_done"] for child in leaves)
        else:
            row["leaf_total"] = int(row["type"] == "ACTIVITY" and row["status"] != "CANCELLED")
            row["leaf_done"] = int(row["leaf_total"] and row["status"] == "DONE")
        row["progress"] = (
            round(row["leaf_done"] * 100 / row["leaf_total"])
            if row["leaf_total"]
            else int(row["status"] == "DONE") * 100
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
