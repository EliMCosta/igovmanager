from django.db import migrations

ROLE = "BUDGET_MANAGER"
CAPABILITY = "governance.indicators.read"


def grant(apps, schema_editor):
    """The budget office reads the measurements of the monitoring records it settles."""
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
    dependencies = [("core", "0029_access_tokens")]

    operations = [migrations.RunPython(grant, revoke)]
