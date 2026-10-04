from django.db import migrations


def _rename(apps, old, new):
    ModuleConfiguration = apps.get_model("core", "ModuleConfiguration")
    for configuration in ModuleConfiguration.objects.all():
        keys = configuration.disabled_keys or []
        if old in keys:
            ModuleConfiguration.objects.filter(pk=configuration.pk).update(
                disabled_keys=sorted({new if key == old else key for key in keys})
            )


def forwards(apps, schema_editor):
    # Tactical plans now live inside the planning cycles; only the demand register stays switchable.
    _rename(apps, "tactical-planning", "planning-demands")


def backwards(apps, schema_editor):
    _rename(apps, "planning-demands", "tactical-planning")


class Migration(migrations.Migration):
    dependencies = [("core", "0012_budget_finance")]

    operations = [migrations.RunPython(forwards, backwards)]
