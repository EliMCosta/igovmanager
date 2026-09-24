from django.db import migrations

MODEL = "governancesettings"


def relabel_content_type(from_label, to_label):
    def relabel(apps, schema_editor):
        alias = schema_editor.connection.alias
        content_types = apps.get_model("contenttypes", "ContentType").objects.using(alias)
        source = content_types.filter(app_label=from_label, model=MODEL).first()
        if source is None:
            return
        # A partial rollback lets post_migrate create the other label too; fold that duplicate into
        # the original row so existing references keep their content type id.
        duplicate = content_types.filter(app_label=to_label, model=MODEL).first()
        if duplicate is not None:
            merge_content_type(apps, alias, duplicate, source)
        source.app_label = to_label
        source.save(update_fields=["app_label"])

    return relabel


def merge_content_type(apps, alias, duplicate, kept):
    permission_model = apps.get_model("auth", "Permission")
    permissions = permission_model.objects.using(alias)
    models = apps.get_models(include_auto_created=True)
    for permission in permissions.filter(content_type=duplicate):
        match = permissions.filter(content_type=kept, codename=permission.codename).first()
        if match is None:
            permission.content_type = kept
            permission.save(update_fields=["content_type"])
            continue
        # Carry group and user grants over without duplicating a grant the holder already has.
        for model in models:
            for field in model._meta.concrete_fields:
                if field.is_relation and field.related_model == permission_model:
                    rows = model.objects.using(alias).filter(**{field.attname: permission.pk})
                    if model._meta.auto_created:
                        (holder,) = (
                            other.attname
                            for other in model._meta.concrete_fields
                            if other.is_relation and other is not field
                        )
                        granted = model.objects.using(alias).filter(**{field.attname: match.pk})
                        rows.filter(**{f"{holder}__in": granted.values(holder)}).delete()
                    rows.update(**{field.attname: match.pk})
        permission.delete()
    content_type_model = apps.get_model("contenttypes", "ContentType")
    for model in models:
        for field in model._meta.concrete_fields:
            if field.is_relation and field.related_model == content_type_model:
                model.objects.using(alias).filter(**{field.attname: duplicate.pk}).update(
                    **{field.attname: kept.pk}
                )
    duplicate.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("core", "0035_governancesettings"),
        ("governance", "0062_restore_sqlite_identifier_protection"),
    ]

    # The model now lives in core with the same table; keep existing permissions attached.
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel(name="GovernanceSettings")]
        ),
        migrations.RunPython(
            relabel_content_type("governance", "core"), relabel_content_type("core", "governance")
        ),
    ]
