from django.db import migrations

VIEWER_ACQUISITION_READS = (
    "management.acquisition-catalogs.read",
    "management.acquisition-conditions.read",
    "management.acquisition-consumption.read",
    "management.acquisition-operations.read",
    "management.acquisition-reversals.read",
)


def seed(apps, schema_editor):
    # Acquisitions arrived after the last VIEWER seeding migration; 0029/0030
    # only extended GOVERNANCE_MANAGER, leaving clean installs without the
    # viewer read grants that the protected-role definition promises.
    Capability = apps.get_model("core", "Capability")
    through = apps.get_model("core", "AccessRole").capabilities.through
    alias = schema_editor.connection.alias
    for code in VIEWER_ACQUISITION_READS:
        cap, _ = Capability.objects.using(alias).get_or_create(
            code=code,
            defaults={
                "name": code.rsplit(".", 1)[0],
                "category": "MANAGEMENT",
                "description": f"{code}.",
            },
        )
        through.objects.using(alias).get_or_create(accessrole_id="VIEWER", capability_id=cap.pk)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0033_restore_identifier_protection"),
        ("governance", "0055_alter_governancesettings_default_language"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
