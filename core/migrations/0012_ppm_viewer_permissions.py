from django.db import migrations


def forward(apps, schema_editor):
    role_model = apps.get_model("core", "AccessRole")
    capability_model = apps.get_model("core", "Capability")
    alias = schema_editor.connection.alias
    viewer = role_model.objects.using(alias).get(code="VIEWER")
    for code in ("portfolio.programs.read", "portfolio.management_portfolios.read"):
        capability = capability_model.objects.using(alias).get(code=code)
        role_model.capabilities.through.objects.using(alias).get_or_create(
            accessrole_id=viewer.pk,
            capability_id=capability.pk,
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0011_management_program_portfolio_permissions")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
