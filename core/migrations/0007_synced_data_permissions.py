from django.db import migrations


def seed_synced_data_permissions(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    through = AccessRole.capabilities.through
    actions = {
        "read": "Consultar dados sincronizados",
        "create": "Criar dados sincronizados",
        "update": "Editar dados sincronizados",
        "delete": "Excluir dados sincronizados",
        "execute": "Operar dados sincronizados",
        "approve": "Aprovar dados sincronizados",
        "publish": "Publicar dados sincronizados",
        "import": "Importar dados sincronizados",
        "export": "Exportar dados sincronizados",
        "assign": "Atribuir dados sincronizados",
        "reassign": "Reatribuir dados sincronizados",
        "review": "Revisar dados sincronizados",
    }
    for action, name in actions.items():
        Capability.objects.get_or_create(
            code=f"operation.synced-data.{action}",
            defaults={
                "name": name,
                "category": "OPERATION",
                "description": f"Permissão explícita de {action} para dados sincronizados.",
            },
        )
    auditor = AccessRole.objects.filter(pk="AUDITOR").first()
    if auditor is not None:
        through.objects.get_or_create(
            accessrole_id=auditor.pk,
            capability_id="operation.synced-data.read",
        )

    # Conflict-resolution tasks used the integration-configuration code
    # before synchronized business data had its own permission namespace.
    # Rewrite those references while the old row is still available so an
    # existing task pool does not keep granting configuration access.
    Task = apps.get_model("work", "Task")
    TaskPoolPolicy = apps.get_model("work", "TaskPoolPolicy")
    Task.objects.filter(required_capability_id="settings.integrations.execute").update(
        required_capability_id="operation.synced-data.execute"
    )
    TaskPoolPolicy.objects.filter(required_capability_id="settings.integrations.execute").update(
        required_capability_id="operation.synced-data.execute"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0006_granular_capability_catalog"),
        ("work", "0002_project_evidence_protection"),
    ]

    operations = [migrations.RunPython(seed_synced_data_permissions, migrations.RunPython.noop)]
