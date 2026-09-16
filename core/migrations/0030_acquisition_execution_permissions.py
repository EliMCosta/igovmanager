from django.db import migrations


def seed(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    Role = apps.get_model("core", "AccessRole")
    alias = schema_editor.connection.alias
    for resource, granted in (
        ("acquisition-conditions", "update"),
        ("acquisition-consumption", "create"),
        ("acquisition-reversals", "create"),
        ("acquisition-operations", "update"),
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
            cap, _ = Capability.objects.using(alias).get_or_create(
                code=f"management.{resource}.{action}",
                defaults={
                    "name": f"{resource} — {action}",
                    "category": "MANAGEMENT",
                    "description": f"{resource} {action}.",
                },
            )
            if action in ("read", granted):
                for role in Role.objects.using(alias).filter(code="GOVERNANCE_MANAGER"):
                    Role.capabilities.through.objects.using(alias).get_or_create(
                        accessrole_id=role.pk, capability_id=cap.pk
                    )


class Migration(migrations.Migration):
    dependencies = [("core", "0029_acquisition_permissions")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
