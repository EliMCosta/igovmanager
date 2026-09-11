from django.db import migrations

RESOURCES = {
    "portfolio.versions": ("PORTFOLIO", "Versões"),
    "portfolio.technical_documents": ("PORTFOLIO", "Documentos técnicos"),
    "governance.releases": ("GOVERNANCE", "Lançamentos"),
    "governance.release_execution": ("GOVERNANCE", "Execução de lançamentos"),
    "governance.release_reversals": ("GOVERNANCE", "Reversão de lançamentos"),
    "operation.release_executors": ("OPERATION", "Executores de lançamentos"),
}


def forward(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    Role = apps.get_model("core", "AccessRole")
    alias = schema_editor.connection.alias
    for resource, (category, label) in RESOURCES.items():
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
            cap, _ = Capability.objects.using(alias).get_or_create(
                code=f"{resource}.{action}",
                defaults={
                    "name": f"{label} — {action}",
                    "description": f"Permissão de {action} para {label}.",
                    "category": category,
                },
            )
            roles = []
            if action == "read" and category != "OPERATION":
                roles.append("VIEWER")
            if resource in {
                "portfolio.versions",
                "portfolio.technical_documents",
                "governance.releases",
                "governance.release_execution",
                "governance.release_reversals",
            }:
                roles.append("GOVERNANCE_MANAGER")
            if action in {
                "read",
                "create",
                "update",
                "delete",
                "execute",
                "import",
                "export",
                "assign",
                "reassign",
            } and resource in {
                "portfolio.versions",
                "portfolio.technical_documents",
                "governance.releases",
                "governance.release_execution",
            }:
                roles.append("SERVICE_ARCHITECT")
            for role in Role.objects.using(alias).filter(code__in=roles):
                Role.capabilities.through.objects.using(alias).get_or_create(
                    accessrole_id=role.pk, capability_id=cap.pk
                )


class Migration(migrations.Migration):
    dependencies = [("core", "0012_ppm_viewer_permissions")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
