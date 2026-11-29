"""Keep module switches when Operation splits into Data, Transparency and a standalone Audit trail."""

from django.db import migrations


def forward(apps, schema_editor):
    ModuleConfiguration = apps.get_model("core", "ModuleConfiguration")
    for configuration in ModuleConfiguration.objects.using(schema_editor.connection.alias):
        disabled = set(configuration.disabled_keys or ())
        added = set()
        if "section-operation" in disabled:
            # Publications, pages and the audit trail used to be switched off with the Operation group.
            added |= {"section-transparency", "audit"}
        if "operation-overview" in disabled:
            added.add("transparency-overview")
        if added - disabled:
            configuration.disabled_keys = sorted(disabled | added)
            configuration.save(update_fields=["disabled_keys"])


class Migration(migrations.Migration):
    dependencies = [("core", "0013_scf_catalog_translations_capability")]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
