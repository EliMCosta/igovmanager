from importlib import import_module

from django.db import migrations


def install(apps, schema_editor):
    import_module("governance.migrations.0008_portfolio_identifier_protection").install(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0023_governance_process_permissions"),
        ("governance", "0039_process_continuous_management"),
        ("work", "0021_project_approach_views"),
        ("integrations", "0009_service_workflow_validation"),
        ("compliance", "0004_alter_assessmentcampaign_options_and_more"),
    ]

    # Keep restored guards on older tables when rolling back. Dropping a newly
    # introduced table also drops its trigger during the owning app's rollback.
    operations = [migrations.RunPython(install, migrations.RunPython.noop)]
