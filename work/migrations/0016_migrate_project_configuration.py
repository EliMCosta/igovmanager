from django.db import migrations


def migrate_configuration(apps, schema_editor):
    db = schema_editor.connection.alias
    Project = apps.get_model("work", "Project")
    Member = apps.get_model("work", "ProjectMember")
    Activity = apps.get_model("work", "ProjectActivity")
    Cycle = apps.get_model("work", "OKRCycle")
    for project in Project.objects.using(db).select_related("product_manager").iterator():
        owner = project.product_manager
        Activity.objects.using(db).create(
            project_id=project.pk,
            actor_id=project.updated_by_id or project.created_by_id,
            event_type="CONFIGURATION_MIGRATED",
            description="Project configuration migrated; previous approach and product manager preserved.",
            metadata={
                "approach": project.approach,
                "product_manager": project.product_manager_id,
                "product_manager_name": (f"{owner.first_name} {owner.last_name}".strip() or owner.username)
                if owner
                else None,
            },
        )
        if owner:
            Member.objects.using(db).get_or_create(
                project_id=project.pk,
                user_id=owner.pk,
                defaults={"unit_id": project.unit_id, "added_by_id": project.created_by_id},
            )
        enabled = (
            project.approach in {"HYBRID", "SCRUM"}
            or Cycle.objects.using(db).filter(project_id=project.pk).exists()
        )
        Project.objects.using(db).filter(pk=project.pk).update(
            approach="TRADITIONAL" if project.approach == "HYBRID" else project.approach,
            okr_enabled=enabled,
        )


def reverse_configuration(apps, schema_editor):
    db = schema_editor.connection.alias
    Project = apps.get_model("work", "Project")
    Activity = apps.get_model("work", "ProjectActivity")
    for event in Activity.objects.using(db).filter(event_type="CONFIGURATION_MIGRATED").iterator():
        Project.objects.using(db).filter(pk=event.project_id).update(
            approach=event.metadata["approach"],
            product_manager_id=event.metadata["product_manager"],
        )


class Migration(migrations.Migration):
    dependencies = [("work", "0015_project_configuration")]
    operations = [migrations.RunPython(migrate_configuration, reverse_configuration)]
