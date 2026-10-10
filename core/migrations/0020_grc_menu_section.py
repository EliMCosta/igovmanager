from django.db import migrations

# Risks and Compliance moved from Management to their own menu section, so their module switch
# no longer inherits from Management. Where Management was off, keep them off explicitly.


def forwards(apps, schema_editor):
    ModuleConfiguration = apps.get_model("core", "ModuleConfiguration")
    for configuration in ModuleConfiguration.objects.all():
        keys = set(configuration.disabled_keys or [])
        if "section-management" in keys and "section-grc" not in keys:
            ModuleConfiguration.objects.filter(pk=configuration.pk).update(
                disabled_keys=sorted(keys | {"section-grc"})
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0019_technical_account")]

    # Going back cannot tell an explicit switch from the inherited one; leaving it off is safe.
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
