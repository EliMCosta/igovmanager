from django.db import migrations


def seed(apps, schema_editor):
    role = apps.get_model("core", "AccessRole")
    capability = apps.get_model("core", "Capability")
    alias = schema_editor.connection.alias
    cap = capability.objects.using(alias).get(code="portfolio.processes.publish")
    for item in role.objects.using(alias).filter(code="SERVICE_ARCHITECT"):
        role.capabilities.through.objects.using(alias).get_or_create(
            accessrole_id=item.pk, capability_id=cap.pk
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0024_restore_domain_identifier_protection")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
