from django.db import migrations


def migrate_deliveries(apps, schema_editor):
    alias = schema_editor.connection.alias
    BacklogItem = apps.get_model("work", "BacklogItem")
    Task = apps.get_model("work", "Task")
    items = list(BacklogItem.objects.using(alias).select_related("project"))
    tasks = {t.pk: t for t in Task.objects.using(alias).filter(project_id__in={i.project_id for i in items})}
    item_by_id = {i.pk: i for i in items}
    errors = []
    for task in Task.objects.using(alias).exclude(backlog_item_id=None):
        item = item_by_id[task.backlog_item_id]
        if task.project_id != item.project_id or task.structure_type != "ACTIVITY":
            errors.append(f"backlog={item.pk}, tarefa={task.pk}: projeto/tipo incompatível")
            continue
        current, seen = task, set()
        while current.parent_id:
            if current.pk in seen or current.parent_id not in tasks:
                errors.append(f"backlog={item.pk}, tarefa={task.pk}: ciclo ou pai incompatível")
                break
            seen.add(current.pk)
            current = tasks[current.parent_id]
            if current.structure_type != "ACTIVITY" or current.backlog_item_id not in {None, item.pk}:
                errors.append(f"backlog={item.pk}, tarefa={task.pk}: hierarquia incompatível")
                break
        else:
            if current.backlog_item_id != item.pk:
                errors.append(f"backlog={item.pk}, tarefa={task.pk}: raiz sem vínculo com o mesmo backlog")
    # Every descendant of a migrated root must agree with that root's association.
    for task in tasks.values():
        current, seen = task, set()
        while current.parent_id and current.pk not in seen:
            seen.add(current.pk)
            current = tasks.get(current.parent_id)
            if current is None:
                break
        if (
            current
            and current.backlog_item_id
            and (
                task.structure_type != "ACTIVITY"
                or task.backlog_item_id not in {None, current.backlog_item_id}
            )
        ):
            errors.append(f"backlog={current.backlog_item_id}, tarefa={task.pk}: associação cruzada")
        if (
            current
            and current.backlog_item_id
            and item_by_id[current.backlog_item_id].state == "DONE"
            and task.status not in {"DONE", "CANCELLED"}
        ):
            errors.append(
                f"backlog={current.backlog_item_id}, tarefa={task.pk}: entrega aceita com tarefa aberta"
            )
    if errors:
        raise RuntimeError("Migração do Backlog interrompida:\n" + "\n".join(errors))

    for item in items:
        delivery = Task.objects.using(alias).create(
            project_id=item.project_id,
            unit_id=item.project.unit_id,
            assignee_id=item.project.manager_id,
            created_by_id=item.project.created_by_id,
            updated_by_id=item.project.updated_by_id,
            structure_type="PACKAGE",
            title=item.title,
            description=item.description,
            acceptance_criteria=item.acceptance_criteria,
            position=item.position,
        )
        roots = [t for t in tasks.values() if t.backlog_item_id == item.pk and t.parent_id is None]
        Task.objects.using(alias).filter(pk__in=[t.pk for t in roots]).update(parent_id=delivery.pk)
        active = [t for t in roots if t.status != "CANCELLED"]
        status = "TODO"
        if roots and not active:
            status = "CANCELLED"
        elif active and all(t.status == "DONE" for t in active):
            status = "DONE"
        elif active and not all(t.status == "TODO" for t in active):
            status = "IN_PROGRESS"
        starts = [t.start_date for t in active if t.start_date]
        ends = [t.due_date for t in active if t.due_date]
        Task.objects.using(alias).filter(pk=delivery.pk).update(
            status=status,
            start_date=min(starts) if starts else None,
            due_date=max(ends) if ends else None,
            closed_at=item.updated_at if status in {"DONE", "CANCELLED"} else None,
        )
        BacklogItem.objects.using(alias).filter(pk=item.pk).update(delivery_id=delivery.pk)


def reverse_empty_backlog(apps, schema_editor):
    if apps.get_model("work", "BacklogItem").objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError(
            "A unificação de entregas com dados não pode ser revertida automaticamente. Restaure o backup anterior à migração."
        )


class Migration(migrations.Migration):
    dependencies = [("work", "0005_unify_backlog_deliveries")]
    operations = [migrations.RunPython(migrate_deliveries, reverse_empty_backlog)]
