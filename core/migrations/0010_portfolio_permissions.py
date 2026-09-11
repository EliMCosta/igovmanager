from django.db import migrations

ACTIONS = (
    "read",
    "create",
    "update",
    "delete",
    "execute",
    "approve",
    "publish",
    "import",
    "export",
    "assign",
    "reassign",
    "review",
)


def forward(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    Role = apps.get_model("core", "AccessRole")
    alias = schema_editor.connection.alias
    links = Role.capabilities.through
    for resource, label in (
        ("applications", "aplicações"),
        ("configuration_items", "itens de configuração"),
        ("products", "produtos"),
    ):
        for action in ACTIONS:
            code = f"portfolio.{resource}.{action}"
            Capability.objects.using(alias).get_or_create(
                code=code,
                defaults={
                    "name": f"Gerenciar {label} — {action}",
                    "description": f"Permissão explícita de {action} para portfolio.{resource}.",
                    "category": "PORTFOLIO",
                },
            )
            if resource != "products":
                old_code = f"portfolio.services.{action}"
                for role_id in (
                    links.objects.using(alias)
                    .filter(capability_id=old_code)
                    .values_list("accessrole_id", flat=True)
                ):
                    links.objects.using(alias).get_or_create(accessrole_id=role_id, capability_id=code)


class Migration(migrations.Migration):
    dependencies = [("core", "0009_standardize_permission_labels")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
