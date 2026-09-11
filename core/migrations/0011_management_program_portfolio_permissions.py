from django.db import migrations


def forward(apps, schema_editor):
    capability = apps.get_model("core", "Capability")
    for resource, label in (
        ("programs", "programas de projetos"),
        ("management_portfolios", "portfólios de gestão"),
    ):
        for action in (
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
        ):
            capability.objects.using(schema_editor.connection.alias).get_or_create(
                code=f"portfolio.{resource}.{action}",
                defaults={
                    "name": f"Gerenciar {label} — {action}",
                    "description": f"Permissão explícita de {action} para portfolio.{resource}.",
                    "category": "PORTFOLIO",
                },
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0010_portfolio_permissions")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
