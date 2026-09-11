from django.db import migrations


def forward(apps, schema_editor):
    from decimal import Decimal

    alias = schema_editor.connection.alias
    Version = apps.get_model("governance", "ItemVersion")
    Dependency = apps.get_model("governance", "VersionDependency")
    fields = {
        "product": ("Product", ("name", "description", "purpose", "audience", "expected_results")),
        **{
            key: (
                model,
                (
                    "name",
                    "description",
                    "audience",
                    "request_instructions",
                    "request_url",
                    "service_hours",
                    "availability_target",
                    "rto_hours",
                    "rpo_hours",
                    "support_contact",
                ),
            )
            for key, model in (
                ("service", "Service"),
                ("application", "Application"),
                ("configuration_item", "ConfigurationItem"),
            )
        },
    }
    versions = {}
    for field, (model, names) in fields.items():
        for item in apps.get_model("governance", model).objects.using(alias).iterator():
            content = {
                name: str(getattr(item, name))
                if isinstance(getattr(item, name), Decimal)
                else getattr(item, name)
                for name in names
            }
            version = Version.objects.using(alias).create(
                **{f"{field}_id": item.pk},
                label="legado",
                unit_id=item.unit_id,
                owner_id=item.owner_id,
                content=content,
                state="LEGACY",
                notes="Conteúdo anterior ao versionamento. Situação por destino ainda não confirmada.",
            )
            versions[(field, item.pk)] = version.pk
    nodes = {}
    for node in apps.get_model("governance", "TopologyNode").objects.using(alias).all():
        for field in fields:
            if (field, getattr(node, f"{field}_id")) in versions:
                nodes[node.pk] = versions[(field, getattr(node, f"{field}_id"))]
    for edge in (
        apps.get_model("governance", "TopologyEdge")
        .objects.using(alias)
        .filter(relation__in=["DEPENDS_ON", "COMPOSED_OF", "HOSTED_ON"])
    ):
        if edge.source_id in nodes and edge.target_id in nodes:
            Dependency.objects.using(alias).create(
                source_id=nodes[edge.source_id],
                accepted_version_id=nodes[edge.target_id],
                relation=edge.relation,
            )
    for revision in (
        apps.get_model("governance", "GuidingDocumentRevision")
        .objects.using(alias)
        .select_related("document")
    ):
        Version.objects.using(alias).create(
            guiding_document_id=revision.document_id,
            guiding_revision_id=revision.pk,
            label=str(revision.revision),
            unit_id=revision.document.unit_id,
            owner_id=revision.document.owner_id,
            state="READY"
            if revision.state == "APPROVED"
            else "DRAFT"
            if revision.state in {"DRAFT", "REVIEW", "RETURNED"}
            else "LEGACY",
            approved_by_id=revision.approved_by_id if revision.state == "APPROVED" else None,
            approved_at=revision.approved_at if revision.state == "APPROVED" else None,
            content={"title": revision.title, "summary": revision.summary},
            notes="Revisão original preservada; vigência e aprovação no módulo documental.",
        )


class Migration(migrations.Migration):
    dependencies = [("governance", "0012_alter_itemversion_owner")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
