"""Microsoft Project XML (MSPDI) schedule exchange."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element, SubElement, tostring

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils.translation import gettext, gettext_lazy, pgettext

from core.models import CapabilityCode
from core.permissions import has_action_capability
from work.models import SchedulingMode

from .models import Project, Task, TaskDependency, TaskStatus, TaskStructure
from .permissions import can_be_assigned, task_queryset_for_user
from .project_queries import workspace_data
from .project_services import (
    WorkCalendar,
    deferred_rollup,
    lock_graph,
    record,
    require_detail,
    require_manager,
)

NAMESPACE = "http://schemas.microsoft.com/project"
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_TASKS = 2000
MINUTES_PER_DAY = 480  # MS Project's default 8-hour working day
# MSPDI PredecessorLink/Type codes.
LINK_TYPES = {"FF": 0, "FS": 1, "SF": 2, "SS": 3}
SNET = 4  # ConstraintType "Start No Earlier Than"
RESOURCE_CODE_PREFIX = "govtic:"


def _hours(value):
    total_seconds = round(Decimal(value) * 3600)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"PT{hours}H{minutes}M{seconds}S"


def export_project(*, actor, project) -> bytes:
    require_detail(actor, project)
    data = workspace_data(project, actor)
    # Cancelled work is not part of the plan MS Project should schedule; drop it with its subtree.
    cancelled = {row["id"] for row in data["tasks"] if row["status"] == TaskStatus.CANCELLED}
    parents = {row["id"]: row["parent"] for row in data["tasks"]}

    def dropped(task_id):
        while task_id:
            if task_id in cancelled:
                return True
            task_id = parents.get(task_id)
        return False

    rows = [row for row in data["tasks"] if not dropped(row["id"])]
    by_id = {row["id"]: row for row in rows}
    uids = {row["id"]: index for index, row in enumerate(rows, start=1)}
    calendar = WorkCalendar(project)
    details = {str(task.pk): task for task in task_queryset_for_user(actor, project.tasks.all())}
    root = Element("Project", xmlns=NAMESPACE)
    SubElement(root, "SaveVersion").text = "14"
    SubElement(root, "Name").text = f"{project.code}.xml"
    SubElement(root, "Title").text = project.title
    SubElement(root, "ScheduleFromStart").text = "1"
    SubElement(root, "StartDate").text = f"{project.planned_start.isoformat()}T08:00:00"
    SubElement(root, "FinishDate").text = f"{project.planned_end.isoformat()}T17:00:00"
    SubElement(root, "MinutesPerDay").text = str(MINUTES_PER_DAY)
    SubElement(root, "CalendarUID").text = "1"
    calendars = SubElement(SubElement(root, "Calendars"), "Calendar")
    SubElement(calendars, "UID").text = "1"
    SubElement(calendars, "Name").text = pgettext("calendar", "Standard")
    SubElement(calendars, "IsBaseCalendar").text = "1"
    exceptions = SubElement(calendars, "Exceptions")
    for day in project.calendar_exceptions.all():
        item = SubElement(exceptions, "Exception")
        period = SubElement(item, "TimePeriod")
        SubElement(period, "FromDate").text = f"{day.date.isoformat()}T00:00:00"
        SubElement(period, "ToDate").text = f"{day.date.isoformat()}T23:59:00"
        SubElement(item, "Occurrences").text = "1"
        SubElement(item, "Name").text = day.label
        SubElement(item, "Type").text = "1"
        SubElement(item, "DayWorking").text = "1" if day.working else "0"
        if day.working:
            times = SubElement(item, "WorkingTimes")
            for start, finish in (("08:00:00", "12:00:00"), ("13:00:00", "17:00:00")):
                slot = SubElement(times, "WorkingTime")
                SubElement(slot, "FromTime").text = start
                SubElement(slot, "ToTime").text = finish
    predecessors = {}
    for dep in data["dependencies"]:
        if not dep["external"] and dep["predecessor"] in uids:
            predecessors.setdefault(dep["successor"], []).append(dep)
    tasks = SubElement(root, "Tasks")
    resources = {}
    for row in rows:
        task = details[row["id"]]
        level, parent = 1, by_id.get(row["parent"])
        while parent:
            level, parent = level + 1, by_id.get(parent["parent"])
        item = SubElement(tasks, "Task")
        SubElement(item, "UID").text = str(uids[row["id"]])
        SubElement(item, "ID").text = str(uids[row["id"]])
        SubElement(item, "Name").text = row["title"]
        SubElement(item, "OutlineLevel").text = str(level)
        SubElement(item, "Summary").text = "1" if row["group"] else "0"
        SubElement(item, "Milestone").text = "1" if row["type"] == TaskStructure.MILESTONE else "0"
        SubElement(item, "Manual").text = "1" if task.scheduling_mode == SchedulingMode.MANUAL else "0"
        if row["start"] and row["end"]:
            start, end = date.fromisoformat(row["start"]), date.fromisoformat(row["end"])
            SubElement(item, "Start").text = f"{row['start']}T08:00:00"
            SubElement(
                item, "Finish"
            ).text = f"{row['end']}T{'08' if row['type'] == 'MILESTONE' else '17'}:00:00"
            days = 0 if row["type"] == TaskStructure.MILESTONE else calendar.duration(start, end)
            SubElement(item, "Duration").text = _hours(days * MINUTES_PER_DAY // 60)
            SubElement(item, "DurationFormat").text = "7"  # days
        SubElement(item, "PercentComplete").text = str(round(row.get("progress", task.percent_complete)))
        if task.estimated_hours:
            SubElement(item, "Work").text = _hours(task.estimated_hours.normalize())
        if task.earliest_start:
            SubElement(item, "ConstraintType").text = str(SNET)
            SubElement(item, "ConstraintDate").text = f"{task.earliest_start.isoformat()}T08:00:00"
        if row.get("deadline"):
            SubElement(item, "Deadline").text = f"{row['deadline']}T17:00:00"
        if task.description:
            SubElement(item, "Notes").text = task.description
        for dep in predecessors.get(row["id"], []):
            link = SubElement(item, "PredecessorLink")
            SubElement(link, "PredecessorUID").text = str(uids[dep["predecessor"]])
            SubElement(link, "Type").text = str(LINK_TYPES[dep["dependency_type"]])
            # LinkLag is in tenths of a minute.
            SubElement(link, "LinkLag").text = str(dep["lag"] * MINUTES_PER_DAY * 10)
            SubElement(link, "LagFormat").text = "7"
        if row["assignee"] and not row["group"]:
            resources.setdefault(
                row["assignee"], (len(resources) + 1, row["assignee_name"], task.assignee.username)
            )
    resource_list = SubElement(root, "Resources")
    for uid, name, username in resources.values():
        resource = SubElement(resource_list, "Resource")
        SubElement(resource, "UID").text = str(uid)
        SubElement(resource, "ID").text = str(uid)
        SubElement(resource, "Name").text = name
        SubElement(resource, "Type").text = "1"  # work
        SubElement(resource, "Code").text = f"{RESOURCE_CODE_PREFIX}{username}"
    assignments = SubElement(root, "Assignments")
    for index, row in enumerate(
        (row for row in rows if row["assignee"] in resources and not row["group"]), 1
    ):
        assignment = SubElement(assignments, "Assignment")
        SubElement(assignment, "UID").text = str(index)
        SubElement(assignment, "TaskUID").text = str(uids[row["id"]])
        SubElement(assignment, "ResourceUID").text = str(resources[row["assignee"]][0])
        SubElement(assignment, "Units").text = "1"
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + tostring(root, encoding="utf-8")


def _text(element, name):
    child = element.find(f"{{{NAMESPACE}}}{name}")
    return (child.text or "").strip() if child is not None else ""


def _date(value):
    return datetime.fromisoformat(value).date() if value else None


def _duration_hours(value):
    """PnDTnHnMnS as hours; MSPDI writes work and durations this way."""
    match = re.fullmatch(
        r"P(?:(\d+(?:\.\d+)?)D)?T?(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?", value
    )
    if not value or not match:
        return None
    days, hours, minutes, seconds = (Decimal(part or 0) for part in match.groups())
    return days * 24 + hours + minutes / 60 + seconds / 3600


def _parse(content):
    if len(content) > MAX_IMPORT_BYTES:
        raise ValidationError(gettext("The file exceeds the 5 MB import limit."))
    try:
        root = ElementTree.fromstring(content, forbid_dtd=True)
    except (ElementTree.ParseError, DefusedXmlException, ValueError) as exc:
        raise ValidationError(gettext("The file is not a valid Microsoft Project XML schedule.")) from exc
    if root.tag != f"{{{NAMESPACE}}}Project":
        raise ValidationError(gettext("The file is not a valid Microsoft Project XML schedule."))
    rows, uids = [], set()
    for element in root.iterfind(f"{{{NAMESPACE}}}Tasks/{{{NAMESPACE}}}Task"):
        uid, name = _text(element, "UID"), _text(element, "Name")
        # UID 0 is the project summary task; blank rows have no name.
        if not name or uid == "0" or _text(element, "IsNull") == "1":
            continue
        if not uid or uid in uids:
            raise ValidationError(
                gettext("Task %(task)s has a missing or duplicate UID.") % {"task": name[:80]}
            )
        uids.add(uid)
        try:
            level = int(_text(element, "OutlineLevel") or 1)
            percent = int(float(_text(element, "PercentComplete") or 0))
            links = [
                {
                    "predecessor": _text(link, "PredecessorUID"),
                    "type": {code: kind for kind, code in LINK_TYPES.items()}[int(_text(link, "Type") or 1)],
                    "lag": round(int(float(_text(link, "LinkLag") or 0)) / (MINUTES_PER_DAY * 10)),
                }
                for link in element.iterfind(f"{{{NAMESPACE}}}PredecessorLink")
            ]
            row = {
                "uid": uid,
                "name": name[:240],
                "level": max(1, level),
                "summary": _text(element, "Summary") == "1",
                "milestone": _text(element, "Milestone") == "1",
                "manual": _text(element, "Manual") == "1",
                "start": _date(_text(element, "Start")),
                "finish": _date(_text(element, "Finish")),
                "deadline": _date(_text(element, "Deadline")),
                "constraint": _date(_text(element, "ConstraintDate"))
                if _text(element, "ConstraintType") == str(SNET)
                else None,
                "work": _duration_hours(_text(element, "Work")),
                "notes": _text(element, "Notes"),
                "percent": min(max(percent, 0), 100),
                "links": links,
            }
        except (ValueError, KeyError, InvalidOperation, OverflowError) as exc:
            raise ValidationError(gettext("Task %(task)s has invalid values.") % {"task": name[:80]}) from exc
        rows.append(row)
        if len(rows) > MAX_IMPORT_TASKS:
            raise ValidationError(
                gettext("The file exceeds the limit of %(count)s tasks.") % {"count": MAX_IMPORT_TASKS}
            )
    assignments = {
        _text(item, "TaskUID"): _text(item, "ResourceUID")
        for item in root.iterfind(f"{{{NAMESPACE}}}Assignments/{{{NAMESPACE}}}Assignment")
    }
    resources = {
        _text(item, "UID"): (_text(item, "Name"), _text(item, "Code"))
        for item in root.iterfind(f"{{{NAMESPACE}}}Resources/{{{NAMESPACE}}}Resource")
    }
    for row in rows:
        row["resource"], row["resource_code"] = resources.get(assignments.get(row["uid"], ""), ("", ""))
    return _text(root, "Title") or _text(root, "Name"), rows


@transaction.atomic
def import_project(*, actor, project, content) -> dict:
    """Append the plan of an MSPDI file (structure, dates, durations, dependencies) to a project.

    Summary tasks become deliveries (top level), work packages (second level) or grouping tasks;
    top-level work outside a summary goes to a new delivery named after the file. Progress stays
    with execution here, so every imported task starts to do. Either the whole file imports or
    nothing does."""
    from .services import create_task

    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_manager(actor, project)
    if not has_action_capability(
        actor, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(project.unit_id or "")
    ):
        raise PermissionDenied(gettext("You can't create this task."))
    if project.status in {"COMPLETED", "CANCELLED"}:
        raise ValidationError(gettext("Tasks cannot be created in a closed project."))
    title, rows = _parse(content)
    if not rows:
        raise ValidationError(gettext("The file has no tasks to import."))
    members = {project.manager_id, *project.memberships.values_list("user_id", flat=True)}
    people, accounts = {}, {}
    for user in get_user_model().objects.filter(pk__in=members, is_active=True):
        accounts[user.username] = user
        for name in (user.get_full_name(), user.username):
            if name:
                people.setdefault(name.casefold(), set()).add(user)
    # Resolve every resource before creating tasks; legacy names must identify a single member.
    for row in rows:
        if row["resource_code"].startswith(RESOURCE_CODE_PREFIX):
            assignee = accounts.get(row["resource_code"][len(RESOURCE_CODE_PREFIX) :])
            if assignee is None:
                raise ValidationError(
                    gettext("Resource %(resource)s is not an active project member.")
                    % {"resource": row["resource"] or row["resource_code"]}
                )
        else:
            matches = people.get(row["resource"].casefold(), set())
            if len(matches) > 1:
                raise ValidationError(
                    gettext(
                        "Resource %(resource)s matches more than one project member. "
                        "Use the resource code from an iGovManager export."
                    )
                    % {"resource": row["resource"]}
                )
            assignee = next(iter(matches), None)
        row["assignee"] = assignee

    candidates = [user for user in (project.manager, actor) if user.pk in members]
    defaults = {}
    for structure in TaskStructure:
        task = Task(project=project, unit_id=project.unit_id, structure_type=structure)
        defaults[structure] = next((user for user in candidates if can_be_assigned(user, task)), None)

    calendar = WorkCalendar(project)
    created, stack, root_delivery, warnings = {}, [], None, []
    with deferred_rollup():
        for index, row in enumerate(rows):
            while stack and stack[-1][0] >= row["level"]:
                stack.pop()
            parent = stack[-1][1] if stack else None
            has_children = index + 1 < len(rows) and rows[index + 1]["level"] > row["level"]
            if row["summary"] or has_children:
                # Deliveries and work packages are the only packages: deeper summaries group subtasks.
                package = parent is None or (
                    parent.structure_type == TaskStructure.PACKAGE and parent.parent_id is None
                )
                structure = TaskStructure.PACKAGE if package else TaskStructure.ACTIVITY
            else:
                structure = TaskStructure.MILESTONE if row["milestone"] else TaskStructure.ACTIVITY
            if (
                parent is not None
                and structure != TaskStructure.ACTIVITY
                and parent.structure_type == TaskStructure.ACTIVITY
            ):
                # Milestones and packages can't sit under a task: attach them to its package.
                while parent is not None and parent.structure_type == TaskStructure.ACTIVITY:
                    parent = parent.parent
            if parent is None and structure != TaskStructure.PACKAGE and not project.is_agile:
                if root_delivery is None:
                    root_delivery = create_task(
                        actor=actor,
                        project=project,
                        title=(title or gettext("Imported schedule"))[:240],
                        structure_type=TaskStructure.PACKAGE,
                        assignee=defaults[TaskStructure.PACKAGE],
                        enforce_required=False,
                    )
                parent = root_delivery
            values = {}
            if structure != TaskStructure.PACKAGE and row["start"] and row["finish"]:
                finish = row["start"] if structure == TaskStructure.MILESTONE else row["finish"]
                values = {
                    "start_date": row["start"],
                    "due_date": finish,
                    "scheduling_mode": "MANUAL" if row["manual"] else "AUTO",
                    "working_duration": 0
                    if structure == TaskStructure.MILESTONE
                    else max(1, calendar.duration(row["start"], finish)),
                    "earliest_start": row["constraint"],
                }
            try:
                estimated_hours = (
                    row["work"].quantize(Decimal("0.01"))
                    if row["work"]
                    and structure == TaskStructure.ACTIVITY
                    and not (row["summary"] or has_children)
                    else None
                )
                task = create_task(
                    actor=actor,
                    project=project,
                    title=row["name"],
                    description=row["notes"],
                    structure_type=structure,
                    parent=parent,
                    assignee=row["assignee"] or defaults[structure],
                    position=index,
                    deadline=row["deadline"] if structure != TaskStructure.PACKAGE else None,
                    estimated_hours=estimated_hours,
                    enforce_required=False,
                    **values,
                )
            except InvalidOperation as exc:
                raise ValidationError(
                    gettext("Task %(task)s has invalid values.") % {"task": row["name"][:80]}
                ) from exc
            except ValidationError as exc:
                raise ValidationError(
                    gettext("Task %(task)s: %(error)s")
                    % {"task": row["name"][:80], "error": " ".join(exc.messages)}
                ) from exc
            created[row["uid"]] = task
            stack.append((row["level"], task))
            if row["percent"] and structure != TaskStructure.PACKAGE:
                warnings.append(row["name"])
    dependencies = 0
    constrained = {row["uid"] for row in rows if row["constraint"]}
    for row in rows:
        successor = created[row["uid"]]
        for link in row["links"]:
            predecessor = created.get(link["predecessor"])
            if predecessor is None:
                raise ValidationError(
                    gettext("Task %(task)s depends on a task missing from the file.")
                    % {"task": row["name"][:80]}
                )
            dependency = TaskDependency(
                predecessor=predecessor,
                successor=successor,
                dependency_type=link["type"],
                lag=link["lag"],
                created_by=actor,
            )
            try:
                dependency.full_clean()
            except ValidationError as exc:
                raise ValidationError(
                    gettext("Dependency of %(task)s: %(error)s")
                    % {"task": row["name"][:80], "error": " ".join(exc.messages)}
                ) from exc
            dependency.save()
            dependencies += 1
        if (
            row["links"]
            and row["uid"] not in constrained
            and successor.scheduling_mode == SchedulingMode.AUTO
        ):
            # Dependencies drive it now; creation pinned its imported start as a constraint.
            Task.objects.filter(pk=successor.pk).update(earliest_start=None)
    from .scheduling import mark_schedule_dirty

    for task in created.values():
        if mark_schedule_dirty(task):
            break
    summary = {"tasks": len(created) + bool(root_delivery), "dependencies": dependencies}
    record(project, actor, "SCHEDULE_IMPORTED", gettext_lazy("Microsoft Project schedule imported."), summary)
    return {**summary, "progress_ignored": warnings}
