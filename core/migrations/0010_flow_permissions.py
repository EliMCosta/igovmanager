from django.db import migrations


ACTIONS = (
    "approve",
    "assign",
    "create",
    "delete",
    "execute",
    "export",
    "import",
    "publish",
    "read",
    "reassign",
    "review",
    "update",
)
ADMIN_ACTIONS = set(ACTIONS) - {"approve", "publish", "review"}


def grant(apps, schema_editor):
    """Upgrade existing catalogs as well as installations seeded by 0002."""
    alias = schema_editor.connection.alias
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    role = AccessRole.objects.using(alias).filter(code="ADMIN", protected=True).first()
    through = AccessRole.capabilities.through
    for action in ACTIONS:
        capability, _ = Capability.objects.using(alias).get_or_create(
            code=f"settings.flows.{action}",
            defaults={
                "name": f"Gerenciar fluxos configuráveis — {action}",
                "category": "SETTINGS",
                "description": f"Permissão explícita de {action} para settings.flows.",
            },
        )
        if role is not None and action in ADMIN_ACTIONS:
            through.objects.using(alias).get_or_create(accessrole=role, capability=capability)


class Migration(migrations.Migration):
    dependencies = [("core", "0009_notification_preferences")]

    # Keep catalog rows and configured grants when rolling application code back.
    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
