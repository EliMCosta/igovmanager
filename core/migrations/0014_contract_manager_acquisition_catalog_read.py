from django.db import migrations

ROLE = "CONTRACT_MANAGER"
CAPABILITY = "management.acquisition-catalogs.read"


def grant(apps, schema_editor):
    """Contract managers award procurement lots, which bring classified items onto the contract."""
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    role = AccessRole.objects.filter(code=ROLE, protected=True).first()
    if role and Capability.objects.filter(code=CAPABILITY).exists():
        role.capabilities.add(CAPABILITY)


def revoke(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    role = AccessRole.objects.filter(code=ROLE, protected=True).first()
    if role:
        role.capabilities.remove(CAPABILITY)


class Migration(migrations.Migration):
    dependencies = [("core", "0013_merge_tactical_planning_module")]

    operations = [migrations.RunPython(grant, revoke)]
