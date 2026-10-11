from django.db import migrations

ROLES = ("GOVERNANCE_MANAGER", "SERVICE_ARCHITECT")
CAPABILITY = "operation.release_executors.read"


def grant(apps, schema_editor):
    """Release planners pick a stage executor; configuring it stays with integration administration."""
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    if not Capability.objects.filter(code=CAPABILITY).exists():
        return
    for role in AccessRole.objects.filter(code__in=ROLES, protected=True):
        role.capabilities.add(CAPABILITY)


def revoke(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    for role in AccessRole.objects.filter(code__in=ROLES, protected=True):
        role.capabilities.remove(CAPABILITY)


class Migration(migrations.Migration):
    dependencies = [("core", "0024_display_preferences")]

    operations = [migrations.RunPython(grant, revoke)]
