from django.db import migrations

# Compliance reports moved from Operation › Exports to the compliance area, so their module
# switch no longer inherits from Exports. Where Exports was off, keep them off explicitly.
FORMER_PARENTS = {"exports", "section-operation"}


def forwards(apps, schema_editor):
    ModuleConfiguration = apps.get_model("core", "ModuleConfiguration")
    for configuration in ModuleConfiguration.objects.all():
        keys = set(configuration.disabled_keys or [])
        if keys & FORMER_PARENTS and "compliance-reports" not in keys:
            ModuleConfiguration.objects.filter(pk=configuration.pk).update(
                disabled_keys=sorted(keys | {"compliance-reports"})
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0017_auditor_governance_segregation_reason")]

    # Going back cannot tell an explicit switch from the inherited one; leaving it off is safe.
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
