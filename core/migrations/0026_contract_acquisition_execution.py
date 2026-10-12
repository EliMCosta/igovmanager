from django.db import migrations

from core.database_protection import ensure_identity_triggers

# Granular codes, each with the read prerequisite its capability carries.
GRANTS = {
    # The manager formalizes supply, reverses, operates and accepts what the reviewer received.
    "CONTRACT_MANAGER": (
        "management.acquisition-conditions.read",
        "management.acquisition-conditions.update",
        "management.acquisition-consumption.approve",
        "management.acquisition-consumption.read",
        "management.acquisition-operations.read",
        "management.acquisition-operations.update",
        "management.acquisition-reversals.create",
        "management.acquisition-reversals.read",
    ),
    # The reviewer records the provisional receipt; accepting it stays with someone else.
    "CONTRACT_INSPECTOR": (
        "management.acquisition-catalogs.read",
        "management.acquisition-consumption.create",
        "management.acquisition-consumption.read",
    ),
}


def grant(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    for code, granted in GRANTS.items():
        role = AccessRole.objects.filter(code=code, protected=True).first()
        if role:
            role.capabilities.add(*Capability.objects.filter(code__in=granted))


def revoke(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    for code, granted in GRANTS.items():
        role = AccessRole.objects.filter(code=code, protected=True).first()
        if role:
            role.capabilities.remove(*granted)


class Migration(migrations.Migration):
    dependencies = [("core", "0025_release_executor_read")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.RunPython(grant, revoke),
        ensure_identity_triggers(),
    ]
