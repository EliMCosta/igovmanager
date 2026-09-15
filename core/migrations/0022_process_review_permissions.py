from django.db import migrations


def seed(apps, schema_editor):
    capability = apps.get_model("core", "Capability")
    role = apps.get_model("core", "AccessRole")
    alias = schema_editor.connection.alias
    for action in ("review", "approve"):
        cap, _ = capability.objects.using(alias).get_or_create(
            code=f"portfolio.processes.{action}",
            defaults={
                "name": f"Process improvement — {action}",
                "category": "PORTFOLIO",
                "description": "Independent process model and outcome review.",
            },
        )
        for item in role.objects.using(alias).filter(code="SERVICE_ARCHITECT"):
            role.capabilities.through.objects.using(alias).get_or_create(
                accessrole_id=item.pk, capability_id=cap.pk
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0021_architecture_permissions")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
