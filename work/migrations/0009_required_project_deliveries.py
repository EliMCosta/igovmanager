from collections import defaultdict

from django.db import migrations
from django.utils import timezone


def regularize(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_057])
    alias = schema_editor.connection.alias
    Project = apps.get_model("work", "Project")
    Task = apps.get_model("work", "Task")
    if Task.objects.using(alias).filter(project__isnull=True, parent__isnull=False).exists():
        raise RuntimeError("Hierarquia incompatível: item sem projeto possui agrupador.")
    projects = list(Project.objects.using(alias).all())
    rows = list(Task.objects.using(alias).filter(project__isnull=False).order_by("position", "pk"))
    by_id = {task.pk: task for task in rows}
    by_project = defaultdict(list)
    children = defaultdict(list)
    # Validate the entire input before changing any project.
    for task in rows:
        by_project[task.project_id].append(task)
        children[task.parent_id].append(task)
        seen = {task.pk}
        current = task
        while current.parent_id:
            parent = by_id.get(current.parent_id)
            if parent is None or parent.project_id != task.project_id:
                raise RuntimeError(f"Hierarquia incompatível no projeto {task.project_id}: {task.pk}")
            if parent.pk in seen:
                raise RuntimeError(f"Ciclo na hierarquia do projeto {task.project_id}: {task.pk}")
            if (
                parent.structure_type == "MILESTONE"
                or parent.source_managed
                or (parent.structure_type == "ACTIVITY" and current.structure_type != "ACTIVITY")
            ):
                raise RuntimeError(f"Agrupador incompatível no projeto {task.project_id}: {parent.pk}")
            seen.add(parent.pk)
            current = parent
    now = timezone.now()
    for project in projects:
        tasks = by_project[project.pk]
        roots = [task for task in tasks if task.parent_id is None]
        deliveries = [task for task in roots if task.structure_type == "PACKAGE"]
        loose = [task for task in roots if task.structure_type != "PACKAGE"]
        ordered = []

        def visit(task, delivery=None, ordered=ordered):
            ordered.append(task)
            if task.structure_type == "PACKAGE":
                if delivery is None:
                    delivery = task
                elif task.parent_id != delivery.pk:
                    task.parent_id = delivery.pk
            for child in children[task.pk]:
                visit(child, delivery)

        for root in roots:
            visit(root)
        if loose or not deliveries:
            delivery = Task.objects.using(alias).create(
                project_id=project.pk,
                unit_id=project.unit_id,
                assignee_id=project.manager_id,
                created_by_id=project.created_by_id,
                updated_by_id=project.updated_by_id,
                title="Entrega complementar" if deliveries else "Entrega principal",
                structure_type="PACKAGE",
                position=max((t.position for t in deliveries), default=-1) + 1,
                status="DONE"
                if project.status == "COMPLETED"
                else "CANCELLED"
                if project.status == "CANCELLED"
                else "TODO",
                closed_at=(project.completed_at or now)
                if project.status in {"COMPLETED", "CANCELLED"}
                else None,
            )
            for task in loose:
                task.parent_id = delivery.pk
            ordered.append(delivery)
            tasks.append(delivery)
        positions = defaultdict(int)
        for task in ordered:
            if task.parent_id:
                task.position = positions[task.parent_id]
                positions[task.parent_id] += 1
        nested = defaultdict(list)
        for task in tasks:
            nested[task.parent_id].append(task)

        def roll(task, nested=nested):
            members = nested[task.pk]
            for child in members:
                roll(child)
            if task.structure_type != "PACKAGE" and not members:
                return
            live = [child for child in members if child.status != "CANCELLED"]
            starts = [child.start_date for child in live if child.start_date]
            ends = [child.due_date for child in live if child.due_date]
            task.start_date = min(starts) if starts else None
            task.due_date = max(ends) if ends else None
            old_status = task.status
            if members:
                task.status = (
                    "CANCELLED"
                    if not live
                    else "DONE"
                    if all(t.status == "DONE" for t in live)
                    else "TODO"
                    if all(t.status == "TODO" for t in live)
                    else "IN_PROGRESS"
                )
            if task.status != old_status:
                task.closed_at = now if task.status in {"DONE", "CANCELLED"} else None

        for task in tasks:
            if task.parent_id is None:
                roll(task)
        Task.objects.using(alias).bulk_update(
            tasks, ["parent", "position", "start_date", "due_date", "status", "closed_at"]
        )


class Migration(migrations.Migration):
    dependencies = [("work", "0008_project_products"), ("governance", "0008_portfolio_identifier_protection")]
    operations = [migrations.RunPython(regularize, migrations.RunPython.noop)]
