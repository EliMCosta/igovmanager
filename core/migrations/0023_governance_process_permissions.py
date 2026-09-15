from django.db import migrations


def seed(apps, schema_editor):
    role = apps.get_model("core", "AccessRole")
    capability = apps.get_model("core", "Capability")
    alias = schema_editor.connection.alias
    # Add only process grants to the built-in role; retain customized grants.
    for item in role.objects.using(alias).filter(code="GOVERNANCE_MANAGER"):
        for cap in capability.objects.using(alias).filter(code__startswith="portfolio.processes."):
            role.capabilities.through.objects.using(alias).get_or_create(
                accessrole_id=item.pk, capability_id=cap.pk
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0022_process_review_permissions")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
