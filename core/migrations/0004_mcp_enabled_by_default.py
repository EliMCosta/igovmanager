from django.db import migrations, models


def enable_mcp(apps, schema_editor):
    # Existing installations follow the new default once, unless an administrator switched it off.
    events = apps.get_model("core", "AuditEvent").objects.filter(object_type="core.governancesettings")
    if events.filter(before__mcp_enabled=True, after__mcp_enabled=False).exists():
        return
    settings_rows = apps.get_model("core", "GovernanceSettings").objects.filter(mcp_enabled=False)
    changed = list(settings_rows.values_list("pk", flat=True))
    if not changed:
        return
    settings_rows.update(mcp_enabled=True)
    # The real model computes the hash chain; this migration is the latest one touching AuditEvent.
    from core.models import AuditEvent

    for pk in changed:
        AuditEvent.append(
            action="UPDATE",
            object_type="core.governancesettings",
            object_id=str(pk),
            source="SYSTEM",
            before={"mcp_enabled": False},
            after={"mcp_enabled": True},
            metadata={"reason": "migration core.0004: MCP access on by default"},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0003_database_protection"),
    ]

    operations = [
        migrations.AlterField(
            model_name="governancesettings",
            name="mcp_enabled",
            field=models.BooleanField(
                default=True,
                help_text="People can create personal keys that let AI agents act with their permissions.",
                verbose_name="Allow MCP access",
            ),
        ),
        migrations.RunPython(enable_mcp, migrations.RunPython.noop),
    ]
