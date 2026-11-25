"""Shared Scrum rules for HTML and API, serialized with project/task mutations."""

from collections import defaultdict
from datetime import datetime, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext, gettext_lazy

from work.models import ProjectApproach, TaskStructure
from work.scrum_models import BacklogState

from .models import BacklogItem, Project, Sprint, SprintItem, Task
from .permissions import can_be_assigned, can_manage_task, can_view_task, task_queryset_for_user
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
            raise ValidationError(gettext("The hierarchy cannot contain cycles."))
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
            raise ProjectConflict(
                gettext("An ancestral or descending delivery is already allocated to a sprint.")
            )


def validate_backlog_structure(task):
    """Enforce acceptance and allocation rules for every task mutation path."""
    previous = Task.objects.filter(pk=task.pk).first() if not task._state.adding else None
    entry = BacklogItem.objects.filter(delivery_id=task.pk).first()
    if entry and (task.project_id != entry.project_id or task.structure_type != TaskStructure.PACKAGE):
        raise ValidationError(gettext("Delivery must remain as a package in the Backlog project."))
    if previous and previous.project_id and previous.project_id != task.project_id:
        accepted_deliveries = list(
            BacklogItem.objects.filter(project_id=previous.project_id, state="DONE").values_list(
                "delivery_id", flat=True
            )
        )
        if accepted_deliveries:
            previous_parents = dict(
                Task.objects.filter(project_id=previous.project_id).values_list("pk", "parent_id")
            )
            if any(task.pk in descendant_ids(previous_parents, delivery) for delivery in accepted_deliveries):
                raise ValidationError(gettext("Reopen the backlog delivery before changing your hierarchy."))
    if not task.project_id:
        return
    accepted_items = list(BacklogItem.objects.filter(project_id=task.project_id, state="DONE"))
    if (
        not accepted_items
        and not SprintItem.objects.filter(allocated=True, item__project_id=task.project_id).exists()
    ):
        # Nothing below reads the hierarchy then; loading it on every task save is O(project size).
        return
    parents = dict(Task.objects.filter(project_id=task.project_id).values_list("pk", "parent_id"))
    old_parents = parents.copy()
    parents[task.pk] = task.parent_id
    for accepted in accepted_items:
        old_members = descendant_ids(old_parents, accepted.delivery_id)
        new_members = descendant_ids(parents, accepted.delivery_id)
        if old_members != new_members:
            raise ValidationError(gettext("Reopen the backlog delivery before changing your hierarchy."))
        if task.pk in new_members and task.status not in {"DONE", "CANCELLED"}:
            raise ValidationError(gettext("Reopen the backlog item before reopening your tasks."))
        if (
            task.pk == accepted.delivery_id
            and previous
            and any(
                getattr(task, field) != getattr(previous, field)
                for field in ("title", "description", "acceptance_criteria")
            )
        ):
            raise ValidationError(gettext("Reopen the backlog delivery before editing your content."))
    validate_allocations(task.project_id, parents)


def validate_project_scrum(project):
    if project.scrum_enabled and project.approach != ProjectApproach.SCRUM:
        raise ValidationError({"scrum_enabled": gettext("Scrum resources require the agile approach.")})
    if project._state.adding:
        return
    previous = Project.objects.get(pk=project.pk)
    if previous.scrum_enabled and project.approach != previous.approach:
        raise ValidationError(gettext("Disable Scrum features before changing the approach."))
    if project.status in {"COMPLETED", "CANCELLED"} and project.sprints.filter(state="ACTIVE").exists():
        raise ValidationError(gettext("Close or cancel active sprint before closing the project."))
    if not project.scrum_enabled and project.sprints.filter(state="ACTIVE").exists():
        raise ValidationError(gettext("Close or cancel active sprint before deactivating Scrum."))
    if (
        not project.scrum_enabled
        and SprintItem.objects.filter(
            allocated=True, sprint__project_id=project.pk, sprint__state="PLANNED"
        ).exists()
    ):
        raise ValidationError(
            gettext("Remove allocated items from planned sprints before deactivating Scrum.")
        )
    if (
        project.planned_start
        and project.planned_end
        and project.sprints.filter(
            Q(start_date__lt=project.planned_start) | Q(end_date__gt=project.planned_end)
        ).exists()
    ):
        raise ValidationError(gettext("The period would leave sprints out of the project."))


def finish_sprint(sprint, *, cancel, justification=""):
    """Return open items to the backlog; the caller validates and saves the sprint."""
    for entry in sprint.items.filter(allocated=True).select_related("item"):
        snapshot(entry, "DONE" if entry.item.state == BacklogState.DONE else "RETURNED")
    sprint.state = "CANCELLED" if cancel else "CLOSED"
    sprint.closed_at = timezone.now()
    sprint.cancellation_reason = justification.strip() if cancel else ""


# Product Backlog decisions the product owner takes without managing the whole project.
BACKLOG_OWNER_OPERATIONS = {"order_backlog", "complete", "reopen", "archive"}


def owns_product(actor, project):
    """The owner of a product or service the project delivers acts as Product Owner."""
    from .project_configuration import project_product_managers

    return project_product_managers(project).filter(pk=actor.pk).exists()


def editable_project(actor, project, *, backlog=False):
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_detail(actor, project)
    if not (backlog and owns_product(actor, project)):
        require_manager(actor, project)
    if not project.scrum_enabled or project.approach != ProjectApproach.SCRUM:
        raise ValidationError(gettext("Enable Scrum resources to edit these records."))
    if project.status in {"COMPLETED", "CANCELLED"}:
        raise ValidationError(gettext("Closed projects only allow consultation."))
    return project


def require_delivery_access(actor, item):
    if not can_view_task(actor, item.delivery):
        raise PermissionDenied(gettext("Restricted delivery."))


def next_position(queryset):
    value = queryset.aggregate(value=Max("position"))["value"]
    return 0 if value is None else value + 1


@transaction.atomic
def save_scrum(*, actor, project, kind, values, pk=None):
    project = editable_project(actor, project, backlog=kind == "backlog" and pk is not None)
    model, fields = {
        "backlog": (BacklogItem, ("title", "description", "acceptance_criteria")),
        "sprints": (Sprint, ("title", "goal", "start_date", "end_date", "capacity_points")),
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
        raise ValidationError(gettext("Only planned sprints and pending items can be edited."))
    if kind == "backlog":
        content = {field: values[field] for field in fields if field in values}
        if "title" in content:
            content["title"] = content["title"].strip()
        delivery_id = values.get("delivery_id")
        if pk:
            if delivery_id and delivery_id != obj.delivery_id:
                raise ValidationError(gettext("Cannot replace backlog delivery."))
            if content and any(content[field] != getattr(obj.delivery, field) for field in content):
                obj.delivery = update_task(actor=actor, task=obj.delivery, **content)
        elif delivery_id:
            if content:
                raise ValidationError(gettext("Select an existing delivery or report a new delivery."))
            delivery = get_object_or_404(
                Task.objects.select_for_update(), pk=delivery_id, project=project, structure_type="PACKAGE"
            )
            if not can_view_task(actor, delivery) or not can_manage_task(actor, delivery):
                raise PermissionDenied(gettext("You cannot add this delivery to backlog."))
            if BacklogItem.objects.filter(delivery=delivery).exists():
                raise ProjectConflict(gettext("The delivery already belongs to backlog."))
            obj.delivery = delivery
        else:
            if not content.get("title"):
                raise ValidationError({"title": gettext_lazy("Enter the title of the deliverable.")})
            delivery_target = Task(
                project=project, unit=project.unit, assignee=project.manager, structure_type="PACKAGE"
            )
            delivery_assignee = (
                project.manager
                if project.manager_id and can_be_assigned(project.manager, delivery_target)
                else None
            )
            obj.delivery = create_task(
                actor=actor, project=project, assignee=delivery_assignee, structure_type="PACKAGE", **content
            )
        if not pk:
            obj.position = next_position(project.backlog_items.all())
        if "story_points" in values:
            obj.story_points = values["story_points"]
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
        gettext_lazy("Scrum log up.") if pk else gettext_lazy("Scrum registration created."),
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
        "points": entry.item.story_points,
        "completed_at": entry.item.completed_at.isoformat() if entry.item.completed_at else None,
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
    *,
    actor,
    project,
    operation,
    item=None,
    sprint=None,
    task=None,
    direction=None,
    justification="",
    source=None,
    destination=None,
    before=None,
    version=None,
    destination_parent=None,
    audit=True,
):
    project = editable_project(actor, project, backlog=operation in BACKLOG_OWNER_OPERATIONS)
    item = (
        get_object_or_404(BacklogItem.objects.select_for_update(), project=project, pk=item) if item else None
    )
    sprint = (
        get_object_or_404(Sprint.objects.select_for_update(), project=project, pk=sprint) if sprint else None
    )
    if item is not None:
        require_delivery_access(actor, item)
    if operation == "move":
        return move_scrum_card(
            actor=actor,
            project=project,
            item=item,
            source=source,
            destination=destination,
            before=before,
            version=version,
        )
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
        raise ValidationError(gettext("Select a backlog item."))
    if operation in {"start", "close", "cancel", "allocate", "remove", "order_sprint"} and sprint is None:
        raise ValidationError(gettext("Select a sprint."))
    if operation in {"order_backlog", "order_sprint"} and direction not in {"up", "down"}:
        raise ValidationError(gettext("Invalid direction."))
    if operation in {"allocate", "remove", "order_sprint"} and sprint.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError(gettext("This sprint only allows consultation."))

    if operation in {"complete", "reopen", "archive"}:
        if operation == "reopen":
            if item.state == "PENDING":
                raise ValidationError(gettext("The item is already pending."))
            item.state = "PENDING"
            item.completed_at = None
        else:
            if item.state != "PENDING":
                raise ValidationError(gettext("The action requires a pending item."))
            if operation == "complete":
                parents = dict(Task.objects.filter(project_id=project.pk).values_list("pk", "parent_id"))
                open_work = Task.objects.filter(
                    pk__in=descendant_ids(parents, item.delivery_id),
                    structure_type__in=["ACTIVITY", "MILESTONE"],
                ).exclude(status__in=["DONE", "CANCELLED"])
                if open_work.exists():
                    raise ValidationError(
                        gettext("Complete or cancel open tasks before completing the item.")
                    )
                item.state = "DONE"
                item.completed_at = timezone.now()
            else:
                if item.sprint_entries.filter(allocated=True).exists():
                    raise ValidationError(gettext("Remove the sprint item before you file it."))
                item.state = "ARCHIVED"
        item.save(update_fields=["state", "completed_at", "updated_at"])
    elif operation == "order_backlog":
        reorder(project.backlog_items.all(), item, direction)
    elif operation in {"link_task", "unlink_task"}:
        if task is None:
            raise ValidationError(gettext("Select an executable manual editing task."))
        task = get_object_or_404(Task.objects.select_for_update(), project=project, pk=task)
        if not can_view_task(actor, task) or not can_manage_task(actor, task):
            raise PermissionDenied(gettext("You cannot link this task."))
        if item.state != "PENDING":
            raise ValidationError(gettext("Reopen the item before changing your tasks."))
        if task.structure_type != TaskStructure.ACTIVITY or task.source_managed:
            raise ValidationError(gettext("Select an executable manual editing task."))
        if not can_view_task(actor, item.delivery) or not can_manage_task(actor, item.delivery):
            raise PermissionDenied(gettext("You can't change the hierarchy of this delivery."))
        if operation == "unlink_task" and not item.tasks.filter(pk=task.pk).exists():
            raise ValidationError(gettext("The task does not belong to this item."))
        previous_parent = task.parent_id
        if operation == "link_task":
            task.parent = item.delivery
        else:
            if destination_parent is None:
                raise ValidationError(gettext("Select the destination parent task."))
            target = get_object_or_404(Task, project=project, pk=destination_parent)
            if not can_view_task(actor, target) or not can_manage_task(actor, target):
                raise PermissionDenied(gettext("Restricted destination parent task."))
            parents = dict(project.tasks.values_list("pk", "parent_id"))
            if target.pk in {item.delivery_id, *descendant_ids(parents, item.delivery_id)}:
                raise ValidationError(gettext("Select a parent task outside the current delivery."))
            task.parent = target
        task.updated_by = actor
        task.full_clean()
        task.save(update_fields=["parent", "updated_by", "updated_at"])
        record(
            project,
            actor,
            "TASK_REPARENTED",
            gettext_lazy("Hierarchy of updated task."),
            {
                "task": str(task.pk),
                "from": str(previous_parent) if previous_parent else None,
                "to": str(task.parent_id) if task.parent_id else None,
            },
        )
    elif operation == "allocate":
        if item.state != "PENDING":
            raise ValidationError(gettext("Select a pending item."))
        if item.sprint_entries.filter(allocated=True).exists():
            raise ProjectConflict(gettext("The item is already allocated to a sprint."))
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
                raise ProjectConflict(gettext("Only planned sprints can start."))
            if not sprint.goal.strip():
                raise ValidationError(gettext("Enter the sprint goal before starting the sprint."))
            if sprint.end_date < timezone.localdate():
                raise ValidationError(gettext("The sprint period has already ended; adjust the dates first."))
            if project.sprints.filter(state="ACTIVE").exists():
                raise ProjectConflict(gettext("An active sprint already exists in this project."))
            sprint.state = "ACTIVE"
        else:
            if sprint.state not in ({"ACTIVE"} if operation == "close" else {"PLANNED", "ACTIVE"}):
                raise ProjectConflict(gettext("Invalid sprint transition."))
            if operation == "cancel" and not justification.strip():
                raise ValidationError(gettext("Please state the reasons for the cancellation."))
            finish_sprint(sprint, cancel=operation == "cancel", justification=justification)
        sprint.full_clean()
        sprint.save()
    else:
        raise ValidationError(gettext("Invalid Scrum action."))
    if not audit:  # a board move records its own single event
        return
    record(
        project,
        actor,
        "SCRUM_ACTION",
        {
            "complete": gettext_lazy("Backlog item complete."),
            "reopen": gettext_lazy("Backlog item reopened."),
            "archive": gettext_lazy("Filed backlog item."),
            "order_backlog": gettext_lazy("Reordered product backlog."),
            "link_task": gettext_lazy("Backlog-related task."),
            "unlink_task": gettext_lazy("Unlinked backlog task."),
            "allocate": gettext_lazy("Item added to sprint."),
            "remove": gettext_lazy("Item removed from sprint."),
            "order_sprint": gettext_lazy("Sprint backlog reordered."),
            "start": gettext_lazy("Sprint initiated."),
            "close": gettext_lazy("Sprint closed; pending items returned to backlog."),
            "cancel": gettext_lazy("Sprint cancelled; pending items returned to backlog."),
        }[operation],
        {
            "operation": operation,
            "item": str(item.pk) if item else None,
            "sprint": str(sprint.pk) if sprint else None,
            "task": str(task.pk) if isinstance(task, Task) else None,
            "justification": justification,
        },
    )


def project_visible_tasks(project, actor, *, with_activities=True):
    """Load a project's visible tasks once and index descendant activities by ancestor."""
    visible_tasks = list(task_queryset_for_user(actor, project.tasks.all()))
    visible_ids = {task.pk for task in visible_tasks}
    if not with_activities:
        return visible_ids, {}
    parents = dict(project.tasks.values_list("pk", "parent_id"))
    activities_by_ancestor = defaultdict(list)
    for task in visible_tasks:
        if task.structure_type != TaskStructure.ACTIVITY:
            continue
        seen = {task.pk}
        current = parents.get(task.pk)
        while current is not None and current not in seen:
            seen.add(current)
            activities_by_ancestor[current].append(task)
            current = parents.get(current)
    return visible_ids, activities_by_ancestor


def scrum_data(project, actor):
    require_detail(actor, project)
    if not project.scrum_visible:
        raise Http404
    visible_ids, activities_by_ancestor = project_visible_tasks(project, actor)
    sprints = list(project.sprints.prefetch_related("items__item__delivery"))
    reports = {s.pk: sprint_report(s, actor, visible_ids=visible_ids) for s in sprints}
    closed_sprints = sorted(
        (s for s in sprints if s.state == "CLOSED"), key=lambda s: s.end_date, reverse=True
    )[:6][::-1]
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
                "story_points": item.story_points,
                "completed_at": item.completed_at,
                "position": item.position,
                "tasks": [
                    {"id": str(t.pk), "title": t.title, "status": t.status}
                    for t in activities_by_ancestor.get(item.delivery_id, ())
                ],
            }
            for item in project.backlog_items.select_related("delivery")
            if item.delivery_id in visible_ids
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
                "capacity_points": s.capacity_points,
                "committed_points": reports[s.pk]["committed"],
                "completed_points": reports[s.pk]["completed"],
                "items": [
                    {
                        "item": str(e.item_id),
                        "position": e.position,
                        "allocated": e.allocated,
                        "result": e.result,
                    }
                    for e in s.items.all()
                    if e.item.delivery_id in visible_ids
                ],
            }
            for s in sprints
        ],
        "average_velocity": velocity(
            project, actor, sprints=closed_sprints, reports=reports, visible_ids=visible_ids
        )["average"],
    }


def move_scrum_card(*, actor, project, item, source, destination, before, version):
    """Called inside scrum_action's transaction and graph/project locks."""
    if item is None:
        raise ValidationError(gettext("Select a backlog item."))
    if not can_view_task(actor, item.delivery):
        raise PermissionDenied(gettext("Restricted delivery."))
    allocation = (
        item.sprint_entries.select_for_update().filter(allocated=True).select_related("sprint").first()
    )
    current_source = allocation.sprint_id if allocation else None
    try:
        expected_version = parse_datetime(version)
    except (ValueError, TypeError):
        expected_version = None
    if current_source != source or expected_version != (
        allocation.updated_at if allocation else item.updated_at
    ):
        raise ProjectConflict(gettext("The allocation or order changed; refresh the board."))
    if allocation and allocation.sprint.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError(gettext("This sprint only allows consultation."))
    target = get_object_or_404(Sprint, project=project, pk=destination) if destination else None
    if target and target.state not in {"PLANNED", "ACTIVE"}:
        raise ValidationError(gettext("This sprint only allows consultation."))
    if not allocation and item.state != "PENDING":
        raise ValidationError(gettext("Select a pending item."))
    if source != destination:
        if allocation:
            scrum_action(
                actor=actor, project=project, operation="remove", item=item.pk, sprint=source, audit=False
            )
        if target:
            scrum_action(
                actor=actor,
                project=project,
                operation="allocate",
                item=item.pk,
                sprint=destination,
                audit=False,
            )
    if target:
        rows = list(target.items.filter(allocated=True).select_related("item__delivery"))
        moving = next(row for row in rows if row.item_id == item.pk)
    else:
        rows = list(
            project.backlog_items.filter(state="PENDING")
            .exclude(sprint_entries__allocated=True)
            .select_related("delivery")
        )
        # Removing an accepted item is valid, but it does not return to the available backlog.
        moving = next((row for row in rows if row.pk == item.pk), None)
    rows = [row for row in rows if row != moving]
    if before:
        index = next((i for i, row in enumerate(rows) if (row.item_id if target else row.pk) == before), None)
        if index is None or moving is None:
            raise ValidationError(gettext("Invalid destination position."))
        reference = rows[index].item if target else rows[index]
        if not can_view_task(actor, reference.delivery):
            raise PermissionDenied(gettext("Restricted destination delivery."))
    else:
        index = len(rows)
    if moving:
        rows.insert(index, moving)
        for position, row in enumerate(rows):
            # Untouched cards keep their version, so concurrent moves elsewhere stay valid.
            if row.position != position or row is moving:
                row.position = position
                row.save(update_fields=["position", "updated_at"])
    record(
        project,
        actor,
        "SCRUM_ACTION",
        gettext_lazy("Busy delivery on the board."),
        {
            "operation": "move",
            "item": str(item.pk),
            "source": str(source) if source else None,
            "destination": str(destination) if destination else None,
            "before": str(before) if before else None,
        },
    )


def _sprint_entries(sprint, actor, *, visible_ids=None):
    """(points, completed date or None) of the committed items a sprint report counts.

    Open sprints count their current allocation; finished ones their snapshots, except
    items removed before the end."""
    rows = []
    entries = (
        sprint.items.all()
        if "items" in getattr(sprint, "_prefetched_objects_cache", {})
        else sprint.items.select_related("item__delivery")
    )
    for entry in entries:
        if visible_ids is not None:
            if entry.item.delivery_id not in visible_ids:
                continue
        elif not can_view_task(actor, entry.item.delivery):
            continue
        if sprint.state in {"PLANNED", "ACTIVE"}:
            if entry.allocated:
                completed = entry.item.completed_at if entry.item.state == BacklogState.DONE else None
                rows.append(
                    (
                        entry.item.story_points,
                        timezone.localtime(completed).date() if completed else None,
                    )
                )
        elif entry.result.get("outcome") in {"DONE", "RETURNED"}:
            completed = entry.result.get("completed_at") if entry.result["outcome"] == "DONE" else None
            rows.append(
                (
                    entry.result.get("points"),
                    timezone.localtime(datetime.fromisoformat(completed)).date() if completed else None,
                )
            )
    return rows


def sprint_report(sprint, actor, *, visible_ids=None):
    """Committed and completed story points, and the daily burndown against the ideal line."""
    rows = _sprint_entries(sprint, actor, visible_ids=visible_ids)
    committed = sum(points for points, _ in rows if points is not None)
    days = (sprint.end_date - sprint.start_date).days
    if sprint.state == "ACTIVE":
        last = min(sprint.end_date, timezone.localdate())
    elif sprint.closed_at:
        last = min(sprint.end_date, timezone.localtime(sprint.closed_at).date())
    else:
        last = sprint.end_date
    burndown = []
    if sprint.state != "PLANNED":
        for offset in range(days + 1):
            day = sprint.start_date + timedelta(days=offset)
            burndown.append(
                {
                    "date": day,
                    "ideal": round(committed * (1 - offset / days), 1) if days else 0,
                    # Only days already lived have an actual value.
                    "remaining": committed
                    - sum(points for points, done in rows if points is not None and done and done <= day)
                    if day <= last
                    else None,
                }
            )
    return {
        "committed": committed,
        "completed": sum(points for points, done in rows if points is not None and done),
        "capacity": sprint.capacity_points,
        "unestimated": sum(points is None for points, _ in rows),
        "burndown": burndown,
    }


def velocity(project, actor, *, limit=6, sprints=None, reports=None, visible_ids=None):
    """Committed and completed points of the latest closed sprints, oldest first."""
    if sprints is None:
        sprints = list(
            project.sprints.filter(state="CLOSED")
            .prefetch_related("items__item__delivery")
            .order_by("-end_date")[:limit]
        )[::-1]
    if visible_ids is None and sprints and reports is None:
        visible_ids, _ = project_visible_tasks(project, actor, with_activities=False)
    history = []
    for sprint in sprints:
        report = (
            reports[sprint.pk]
            if reports is not None and sprint.pk in reports
            else sprint_report(sprint, actor, visible_ids=visible_ids)
        )
        history.append({"sprint": sprint, "committed": report["committed"], "completed": report["completed"]})
    return {
        "sprints": history,
        "average": round(sum(row["completed"] for row in history) / len(history), 1) if history else None,
    }
