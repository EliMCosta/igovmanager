from django.db import migrations

ROLE = "GOVERNANCE_MANAGER"
CAPABILITY = "management.acquisition-consumption.approve"


def grant(apps, schema_editor):
    """Definitive acceptance split from the receipt that governance managers already recorded."""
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
    dependencies = [("core", "0004_procurement_documents_setting")]

    operations = [migrations.RunPython(grant, revoke)]
