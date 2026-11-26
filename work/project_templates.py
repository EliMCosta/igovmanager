"""Project templates: global project models a new project starts from, or that mirror an existing one.

Rows refer to each other by item code (parent, predecessors, cost delivery), so the editor, the API
and ``template_from_project`` all hand ``save_template`` the same plain dicts."""

import re
from graphlib import CycleError, TopologicalSorter

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import has_action_capability

from .models import (
    ProjectApproach,
    ProjectCharter,
    ProjectCost,
    ProjectRisk,
    ProjectStakeholder,
    ProjectTemplate,
    ProjectTemplateCost,
    ProjectTemplateDependency,
    ProjectTemplateItem,
    ProjectTemplateRisk,
    ProjectTemplateStakeholder,
    SchedulingMode,
    TaskDependency,
    TaskStatus,
    TaskStructure,
)

ITEM_FIELDS = (
    "code",
    "title",
    "structure_type",
    "parent",
    "working_duration",
    "predecessors",
    "description",
    "acceptance_criteria",
    "estimated_hours",
    "task_template",
    "required_role",
    "required_capability",
)
DEPENDENCY = re.compile(
    r"(?P<code>[A-Za-z0-9_.-]+)(?:\s+(?P<type>FS|SS|FF|SF)?\s*(?P<lag>[+-]\s*\d+)?)?", re.IGNORECASE
)


def can_manage_templates(actor) -> bool:
    """Templates are global configuration, kept with flows and task templates."""
    return has_action_capability(actor, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id="")


def visible_templates(actor):
    templates = ProjectTemplate.objects.all()
    return templates if can_manage_templates(actor) else templates.filter(active=True)


def parse_dependencies(text) -> list[tuple[str, str, int]]:
    """``"A, B SS+2, C FF-1"`` → [(code, type, lag)]; the type defaults to finish → start."""
    result = []
    for entry in (text or "").replace(";", ",").split(","):
        if not (entry := entry.strip()):
            continue
        match = DEPENDENCY.fullmatch(entry)
        if match is None:
            raise ValidationError(
                gettext(
                    "Write predecessors as CODE, optionally followed by FS, SS, FF or SF and +/- days: {entry}"
                ).format(entry=entry)
            )
        lag = int(match["lag"].replace(" ", "")) if match["lag"] else 0
        result.append((match["code"], (match["type"] or "FS").upper(), lag))
    return result


def _link(code, kind, lag) -> str:
    return code + ("" if kind == "FS" and not lag else f" {kind}") + (f"{lag:+d}" if lag else "")


def format_dependencies(item) -> str:
    return ", ".join(_link(dep.predecessor.code, dep.dependency_type, dep.lag) for dep in item.incoming.all())


def item_rows(template) -> list[dict]:
    """The template's items as ``save_template`` takes them."""
    items = template.items.select_related(
        "parent", "task_template", "required_role", "required_capability"
    ).prefetch_related(
        Prefetch(
            "incoming",
            ProjectTemplateDependency.objects.select_related("predecessor").order_by("predecessor__position"),
        )
    )
    return [
        {
            name: (
                item.parent.code
                if name == "parent" and item.parent_id
                else ""
                if name == "parent"
                else format_dependencies(item)
                if name == "predecessors"
                else getattr(item, name)
            )
            for name in ITEM_FIELDS
        }
        for item in items
    ]


def rows_of(template) -> dict[str, list[dict]]:
    """Every row list of the template, as ``save_template`` takes them."""
    return {
        "items": item_rows(template),
        "stakeholders": list(template.stakeholders.values("name", "role", "expectations")),
        "risks": list(template.risks.values("title", "probability", "impact", "assessment", "response")),
        "costs": [
            {"delivery": cost.delivery.code, "description": cost.description, "estimated": cost.estimated}
            for cost in template.costs.select_related("delivery")
        ],
    }


def _item_error(code, exc):
    message = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    return ValidationError(gettext("Item {code}: {error}").format(code=code, error=message))


@transaction.atomic
def save_template(*, actor, template: ProjectTemplate, items=(), stakeholders=(), risks=(), costs=()):
    """Save the template and replace its rows; nothing outside the template refers to them."""
    if not can_manage_templates(actor):
        raise PermissionDenied(gettext("You can't manage project templates."))
    if not template._state.adding and template.pk:
        ProjectTemplate.objects.select_for_update().filter(pk=template.pk).exists()
    template.full_clean()
    template.save()
    for rows in (template.items, template.stakeholders, template.risks):
        rows.all().delete()  # items cascade to their dependencies and costs
    by_code, links = {}, []
    for position, row in enumerate(items):
        code = (row.get("code") or "").strip()
        item = ProjectTemplateItem(
            template=template,
            position=position,
            **{
                name: row.get(name)
                for name in ITEM_FIELDS
                if name not in {"code", "parent", "predecessors"} and row.get(name) is not None
            },
            code=code,
        )
        try:
            if code in by_code:
                raise ValidationError(gettext("The code is repeated."))
            parent_code = (row.get("parent") or "").strip()
            if parent_code and parent_code not in by_code:
                raise ValidationError(gettext("The parent item must come earlier in the list."))
            item.parent = by_code.get(parent_code)
            _validate_item(template, item)
            item.full_clean()
        except ValidationError as exc:
            raise _item_error(code or position + 1, exc) from exc
        item.save()
        by_code[code] = item
        try:
            links += [(item, *link) for link in parse_dependencies(row.get("predecessors"))]
        except ValidationError as exc:
            raise _item_error(code, exc) from exc
    parents = {item.parent_id for item in by_code.values() if item.parent_id}
    graph = {code: set() for code in by_code}
    for successor, code, kind, lag in links:
        predecessor = by_code.get(code)
        try:
            if predecessor is None:
                raise ValidationError(gettext("Unknown predecessor {code}.").format(code=code))
            if any(
                end.structure_type == TaskStructure.PACKAGE or end.pk in parents
                for end in (predecessor, successor)
            ):
                raise ValidationError(gettext("Dependencies cannot involve parent tasks."))
            if predecessor.pk == successor.pk:
                raise ValidationError(gettext("A task cannot depend on itself."))
            dependency = ProjectTemplateDependency(
                predecessor=predecessor, successor=successor, dependency_type=kind, lag=lag
            )
            dependency.full_clean()
        except ValidationError as exc:
            raise _item_error(successor.code, exc) from exc
        dependency.save()
        graph[successor.code].add(code)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValidationError(gettext("Dependency would create a cycle.")) from exc
    for model, rows in ((ProjectTemplateStakeholder, stakeholders), (ProjectTemplateRisk, risks)):
        for row in rows:
            record = model(template=template, **row)
            record.full_clean()
            record.save()
    for row in costs:
        row = dict(row)
        delivery = by_code.get((row.pop("delivery", "") or "").strip())
        if delivery is None or delivery.structure_type != TaskStructure.PACKAGE:
            raise ValidationError(
                gettext("Select a delivery or a work package of this template for each cost.")
            )
        cost = ProjectTemplateCost(template=template, delivery=delivery, **row)
        cost.full_clean()
        cost.save()
    return template


def _validate_item(template, item):
    """The project hierarchy rules (work.hierarchy), checked before any project exists."""
    parent, kind = item.parent, item.structure_type
    if parent is None:
        if template.approach == ProjectApproach.TRADITIONAL and kind != TaskStructure.PACKAGE:
            raise ValidationError(gettext("Project tasks and milestones must belong to a delivery."))
    elif parent.structure_type == TaskStructure.MILESTONE:
        raise ValidationError(gettext("Milestones and items of external origin cannot group items."))
    elif parent.structure_type == TaskStructure.ACTIVITY and kind != TaskStructure.ACTIVITY:
        raise ValidationError(gettext("Tasks group only subtasks."))
    elif kind == TaskStructure.PACKAGE and parent.parent_id:
        raise ValidationError(gettext("Work packages cannot contain other packages."))
    if item.required_role_id and item.required_capability_id:
        raise ValidationError(gettext("Select either a required role or a required permission."))
    if item.required_role_id and not item.required_role.active:
        raise ValidationError(gettext("The required role must be active."))
    if item.task_template_id and not item.task_template.active:
        raise ValidationError(gettext("This task template is inactive."))
    if kind == TaskStructure.ACTIVITY:
        if not item.working_duration:
            raise ValidationError(gettext("A task lasts at least one working day."))
    else:
        item.working_duration = 0


@transaction.atomic
def apply_template(*, actor, project, template: ProjectTemplate):
    """Seed a new project: WBS tasks, dependencies, charter, stakeholders, risks and costs.

    Tasks are scheduled automatically from the project's planned start."""
    from .project_services import calculate_schedule, deferred_rollup, schedule_dependencies, schedule_tasks
    from .scheduling import persist_calculation
    from .services import NOT_GIVEN, create_task

    tasks = {}
    with deferred_rollup():
        for item in template.items.select_related(
            "task_template", "required_role", "required_capability"
        ).order_by("position"):
            package = item.structure_type == TaskStructure.PACKAGE
            pooled = item.required_role_id or item.required_capability_id
            try:
                tasks[item.pk] = create_task(
                    actor=actor,
                    project=project,
                    title=item.title,
                    description=item.description or NOT_GIVEN,
                    acceptance_criteria=item.acceptance_criteria or NOT_GIVEN,
                    estimated_hours=NOT_GIVEN if item.estimated_hours is None else item.estimated_hours,
                    structure_type=item.structure_type,
                    parent=tasks.get(item.parent_id),
                    position=item.position,
                    assignee=None if pooled else project.manager,
                    required_role=item.required_role,
                    required_capability=item.required_capability,
                    scheduling_mode=None if package else SchedulingMode.AUTO,
                    working_duration=None if package else item.working_duration,
                    template=item.task_template,
                    enforce_required=False,
                )
            except PermissionDenied as exc:
                raise ValidationError(
                    gettext("You can't create the template's tasks in this project.")
                ) from exc
            except ValidationError as exc:
                raise ValidationError(
                    gettext("Template item {code}: {error}").format(
                        code=item.code, error=" ".join(exc.messages)
                    )
                ) from exc
    for dep in ProjectTemplateDependency.objects.filter(successor__template=template):
        dependency = TaskDependency(
            predecessor=tasks[dep.predecessor_id],
            successor=tasks[dep.successor_id],
            dependency_type=dep.dependency_type,
            lag=dep.lag,
            created_by=actor,
        )
        dependency.full_clean()
        dependency.save()
    if template.has_charter:
        ProjectCharter(
            project=project, **{field: getattr(template, field) for field in ProjectTemplate.CHARTER_FIELDS}
        ).save()
    for row in template.stakeholders.all():
        ProjectStakeholder(
            project=project, name=row.name, role=row.role, expectations=row.expectations
        ).save()
    for row in template.risks.all():
        risk = ProjectRisk(
            project=project,
            title=row.title,
            probability=row.probability,
            impact=row.impact,
            assessment=row.assessment,
            response=row.response,
        )
        risk.full_clean()
        risk.save()
    for row in template.costs.all():
        cost = ProjectCost(
            project=project,
            delivery=tasks[row.delivery_id],
            description=row.description,
            estimated=row.estimated,
        )
        cost.full_clean()
        cost.save()
    if tasks:
        schedule = schedule_tasks([project])
        changes, conflicts, _ = calculate_schedule(
            projects=[project], tasks=schedule, dependencies=schedule_dependencies([project]), changes={}
        )
        if conflicts:
            raise ValidationError(conflicts)
        persist_calculation(actor, project, {"changes": [{**c, "project": str(project.pk)} for c in changes]})


@transaction.atomic
def template_from_project(*, actor, project, name=None) -> ProjectTemplate:
    """An inactive template mirroring the project's plan: open structure, durations, dependencies,
    charter, stakeholders, risks and estimated costs. People, dates and progress stay behind."""
    from .permissions import can_view_project_detail, task_queryset_for_user
    from .project_services import WorkCalendar

    if not can_manage_templates(actor) or not can_view_project_detail(actor, project):
        raise PermissionDenied(gettext("You can't make a template of this project."))
    visible = task_queryset_for_user(actor, project.tasks.all()).exclude(status=TaskStatus.CANCELLED)
    tasks = list(
        visible.filter(source_managed=False)
        .select_related("template", "required_role", "required_capability")
        .order_by("position", "created_at", "pk")
    )
    children = {}
    for task in tasks:
        children.setdefault(task.parent_id, []).append(task)
    calendar = WorkCalendar(project)
    codes, items = {}, []

    def walk(parent, prefix):
        for number, task in enumerate(children.get(parent and parent.pk, []), start=1):
            codes[task.pk] = code = f"{prefix}{number}"
            if task.structure_type != TaskStructure.ACTIVITY:
                duration = 0
            elif task.working_duration:
                duration = min(task.working_duration, 3650)
            elif task.start_date and task.due_date:
                duration = min(max(1, calendar.duration(task.start_date, task.due_date)), 3650)
            else:
                duration = 1
            items.append(
                {
                    "code": code,
                    "title": task.title,
                    "structure_type": task.structure_type,
                    "parent": codes.get(task.parent_id, ""),
                    "working_duration": duration,
                    "task": task,
                    "description": task.description,
                    "acceptance_criteria": task.acceptance_criteria,
                    "estimated_hours": task.estimated_hours,
                    "task_template": task.template if task.template_id and task.template.active else None,
                    "required_role": task.required_role
                    if task.required_role_id and task.required_role.active
                    else None,
                    "required_capability": task.required_capability,
                }
            )
            walk(task, f"{code}.")

    walk(None, "")
    incoming = {}
    for dep in TaskDependency.objects.filter(predecessor__in=tasks, successor__in=tasks).order_by(
        "created_at"
    ):
        if dep.predecessor_id in codes and dep.successor_id in codes:
            incoming.setdefault(dep.successor_id, []).append(
                _link(codes[dep.predecessor_id], dep.dependency_type, dep.lag)
            )
    for row in items:
        row["predecessors"] = ", ".join(incoming.get(row.pop("task").pk, []))
    base = (name or gettext("{title} (template)").format(title=project.title))[:150]
    name, n = base, 1
    while ProjectTemplate.objects.filter(name=name).exists():
        n += 1
        name = f"{base} {n}"
    charter = ProjectCharter.objects.filter(project=project).first()
    template = ProjectTemplate(
        name=name,
        active=False,
        project_description=project.description,
        approach=project.approach,
        priority=project.priority,
        scrum_enabled=project.scrum_enabled,
        default_scheduling_mode=project.default_scheduling_mode,
        **{field: getattr(charter, field) if charter else "" for field in ProjectTemplate.CHARTER_FIELDS},
    )
    return save_template(
        actor=actor,
        template=template,
        items=items,
        stakeholders=[
            {"name": row.name, "role": row.role, "expectations": row.expectations}
            for row in project.stakeholders.all()
        ],
        risks=[
            {
                "title": row.title,
                "probability": row.probability,
                "impact": row.impact,
                "assessment": row.assessment,
                "response": row.response,
            }
            for row in project.project_risks.all()
        ],
        costs=[
            {"delivery": codes[row.delivery_id], "description": row.description, "estimated": row.estimated}
            for row in project.costs.all()
            if row.delivery_id in codes
        ],
    )
