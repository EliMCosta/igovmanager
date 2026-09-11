from django.db import migrations
from django.core.management.color import no_style


TARGETS = (
    ("APPLICATION", "Application", "application", "applications"),
    ("COMPONENT", "ConfigurationItem", "configuration_item", "configuration_items"),
)
CONSUMERS = (
    ("governance", "PlanningNeed"),
    ("governance", "PlanningAction"),
    ("governance", "ICTStrategicObjectiveVersion"),
    ("governance", "GovernanceRisk"),
    ("compliance", "ProgramControl"),
)


def preflight(apps, connection):
    Service = apps.get_model("governance", "Service")
    Node = apps.get_model("governance", "TopologyNode")
    alias = connection.alias
    errors = []
    counts = {}
    tables = set(connection.introspection.table_names())
    with connection.cursor() as cursor:
        node_columns = {
            column.name
            for column in connection.introspection.get_table_description(cursor, Node._meta.db_table)
        }
    extra_node_links = [
        field
        for field in (
            "product_id",
            "application_id",
            "configuration_item_id",
            "process_id",
            "contract_id",
            "supplier_id",
        )
        if field in node_columns
    ]
    for kind, model_name, _field, _plural in TARGETS:
        source = Service.objects.using(alias).filter(service_type=kind)
        counts[kind] = source.count()
        Target = apps.get_model("governance", model_name)
        if (
            Target._meta.db_table in tables
            and Target.objects.using(alias).filter(pk__in=source.values("pk")).exists()
        ):
            errors.append(f"{kind}: identificadores já presentes no destino")
        for app, name in CONSUMERS:
            Model = apps.get_model(app, name)
            through = Model._meta.get_field("services").remote_field.through
            counts[f"{kind}.{name}"] = (
                through.objects.using(alias).filter(service_id__in=source.values("pk")).count()
            )
        expected_kind = "CI" if kind == "COMPONENT" else kind
        for item in source.iterator():
            nodes = Node.objects.using(alias).filter(service_id=item.pk)
            if nodes.count() != 1:
                errors.append(f"{item.pk}: esperado exatamente um nó de topologia")
            elif nodes.exclude(kind=expected_kind, unit_id=item.unit_id).exists():
                errors.append(f"{item.pk}: tipo ou unidade do nó divergente")
            if any(nodes.filter(**{field + "__isnull": False}).exists() for field in extra_node_links):
                errors.append(f"{item.pk}: nó vinculado a mais de um cadastro local")
            for name in ("PerformanceIndicator", "ContinuityPlan"):
                linked = apps.get_model("governance", name).objects.using(alias).filter(service_id=item.pk)
                counts[f"{kind}.{name}"] = counts.get(f"{kind}.{name}", 0) + linked.count()
                if linked.exclude(unit_id=item.unit_id).exists():
                    errors.append(f"{item.pk}: unidade divergente em {name}")
    if (
        Service.objects.using(alias)
        .exclude(service_type__in=["BUSINESS", "TECHNICAL", "APPLICATION", "COMPONENT"])
        .exists()
    ):
        errors.append("Tipo desconhecido no cadastro de serviços")
    if errors:
        raise RuntimeError("Migração de portfólio bloqueada: " + "; ".join(errors))
    return counts


def migrate_records(apps, schema_editor):
    connection = schema_editor.connection
    alias = connection.alias
    preflight(apps, connection)
    Service = apps.get_model("governance", "Service")
    Node = apps.get_model("governance", "TopologyNode")
    for kind, model_name, field, plural in TARGETS:
        Target = apps.get_model("governance", model_name)
        for source in Service.objects.using(alias).filter(service_type=kind).iterator():
            payload = {f.attname: getattr(source, f.attname) for f in Target._meta.concrete_fields}
            # Django initializes automatic timestamps on insertion; restore the original dates explicitly.
            Target.objects.using(alias).bulk_create([Target(**payload)])
            Target.objects.using(alias).filter(pk=source.pk).update(
                created_at=payload["created_at"], updated_at=payload["updated_at"]
            )
            target = Target.objects.using(alias).get(pk=source.pk)
            if any(getattr(target, key) != value for key, value in payload.items()):
                raise RuntimeError(f"Atributos divergentes após migração: {source.pk}")
            for app, name in CONSUMERS:
                Model = apps.get_model(app, name)
                old = Model._meta.get_field("services").remote_field.through
                new = Model._meta.get_field(plural).remote_field.through
                owner_field = next(
                    f.attname for f in old._meta.fields if f.is_relation and f.related_model != Service
                )
                target_field = next(
                    f.attname for f in new._meta.fields if f.is_relation and f.related_model == Target
                )
                rows = list(old.objects.using(alias).filter(service_id=source.pk).values("id", owner_field))
                new.objects.using(alias).bulk_create(
                    [new(**row, **{target_field: source.pk}) for row in rows]
                )
                old.objects.using(alias).filter(service_id=source.pk).delete()
            for name in ("PerformanceIndicator", "ContinuityPlan"):
                apps.get_model("governance", name).objects.using(alias).filter(service_id=source.pk).update(
                    service_id=None, **{field + "_id": source.pk}
                )
            Node.objects.using(alias).filter(service_id=source.pk).update(
                service_id=None, **{field + "_id": source.pk}
            )
            # Every real FK must have been transferred. Never cascade-delete an overlooked consumer.
            for relation in Service._meta.related_objects:
                if relation.many_to_many:
                    through = relation.through
                    fk = next(
                        f.attname
                        for f in through._meta.fields
                        if f.is_relation and f.related_model == Service
                    )
                    remaining = through.objects.using(alias).filter(**{fk: source.pk}).exists()
                else:
                    remaining = (
                        relation.related_model.objects.using(alias)
                        .filter(**{relation.field.attname: source.pk})
                        .exists()
                    )
                if remaining:
                    raise RuntimeError(
                        f"Vínculo não migrado: {relation.related_model._meta.label} / {source.pk}"
                    )
            Service.objects.using(alias).filter(pk=source.pk)._raw_delete(alias)
    through_models = [
        apps.get_model(app, name)._meta.get_field(plural).remote_field.through
        for app, name in CONSUMERS
        for _, _, _, plural in TARGETS
    ]
    for statement in connection.ops.sequence_reset_sql(no_style(), through_models):
        schema_editor.execute(statement)
    if Service.objects.using(alias).exclude(service_type__in=["BUSINESS", "TECHNICAL"]).exists():
        raise RuntimeError("Restaram registros técnicos no catálogo de serviços")


def reverse_empty(apps, schema_editor):
    for name in ("Application", "ConfigurationItem", "Product"):
        if apps.get_model("governance", name).objects.using(schema_editor.connection.alias).exists():
            raise RuntimeError("A reversão de portfólio com dados exige restauração do backup.")


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0005_application_configurationitem_product_and_more"),
        ("compliance", "0003_programcontrol_applications_and_more"),
        ("core", "0009_standardize_permission_labels"),
    ]
    operations = [migrations.RunPython(migrate_records, reverse_empty)]
