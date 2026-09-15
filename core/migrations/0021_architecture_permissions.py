from django.db import migrations


def seed(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    Role = apps.get_model("core", "AccessRole")
    alias = schema_editor.connection.alias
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
            code=f"governance.architecture.{action}",
            defaults={
                "name": f"Enterprise architecture — {action}",
                "category": "GOVERNANCE",
                "description": f"Architecture {action} within the assigned unit scope.",
            },
        )
        for role in Role.objects.using(alias).filter(code="SERVICE_ARCHITECT"):
            Role.capabilities.through.objects.using(alias).get_or_create(
                accessrole_id=role.pk, capability_id=cap.pk
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0020_security_record_protection")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
