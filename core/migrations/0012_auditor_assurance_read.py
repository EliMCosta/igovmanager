from django.db import migrations


CAPABILITY = "compliance.assurance.read"


def add_assurance_capability(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    capability, _ = Capability.objects.get_or_create(
        code=CAPABILITY,
        defaults={
            "name": "Consultar evidências de conformidade",
            "category": "COMPLIANCE",
            "description": "Consultar registros, evidências e relatórios de conformidade para asseguração independente.",
        },
    )
    auditor = AccessRole.objects.filter(code="AUDITOR", protected=True).first()
    if auditor:
        auditor.capabilities.add(capability)


def remove_assurance_capability(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    capability = Capability.objects.filter(code=CAPABILITY).first()
    if capability:
        capability.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0011_work_capabilities"),
    ]

    operations = [
        migrations.RunPython(add_assurance_capability, remove_assurance_capability),
    ]
