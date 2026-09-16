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
            code=f"management.acquisition-catalogs.{action}",
            defaults={
                "name": f"Acquisition catalogs — {action}",
                "category": "MANAGEMENT",
                "description": f"Acquisition catalog {action}.",
            },
        )
        if action not in {"read", "import", "publish", "execute"}:
            continue
        for role in Role.objects.using(alias).filter(code="GOVERNANCE_MANAGER"):
            Role.capabilities.through.objects.using(alias).get_or_create(
                accessrole_id=role.pk, capability_id=cap.pk
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0028_business_semver_guards")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
