from django.db import migrations, models

from core.database_protection import ensure_identity_triggers

ACTIONS = (
    "approve",
    "assign",
    "create",
    "delete",
    "execute",
    "export",
    "import",
    "publish",
    "read",
    "reassign",
    "review",
    "update",
)
MANAGER_ACTIONS = set(ACTIONS) - {"approve", "publish", "review"}


def grant(apps, schema_editor):
    """Existing catalogs gain budget and finance; governance managers manage it and readers read it."""
    alias = schema_editor.connection.alias
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    roles = {
        role.code: role
        for role in AccessRole.objects.using(alias).filter(
            code__in=["GOVERNANCE_MANAGER", "VIEWER"], protected=True
        )
    }
    through = AccessRole.capabilities.through
    for action in ACTIONS:
        capability, _ = Capability.objects.using(alias).get_or_create(
            code=f"governance.budget.{action}",
            defaults={
                "name": f"Manage budget and finance — {action}",
                "category": "GOVERNANCE",
                "description": f"Explicit {action} permission for governance.budget.",
            },
        )
        grantees = [roles.get("GOVERNANCE_MANAGER")] if action in MANAGER_ACTIONS else []
        if action == "read":
            grantees.append(roles.get("VIEWER"))
        for role in filter(None, grantees):
            through.objects.using(alias).get_or_create(accessrole=role, capability=capability)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0011_renewal_decision_window"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="governancesettings",
            name="payment_term_days",
            field=models.PositiveSmallIntegerField(default=30, verbose_name="Payment term (days)"),
        ),
        # Keep catalog rows and configured grants when rolling application code back.
        migrations.RunPython(grant, migrations.RunPython.noop),
        ensure_identity_triggers(),
    ]
