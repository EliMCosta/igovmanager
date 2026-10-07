from django.db import migrations

OLD = "Independência da função de auditoria em relação à gestão de conformidade."
NEW = "Independence of the audit function from governance management."


def rule(apps):
    SegregationRule = apps.get_model("core", "SegregationRule")
    return SegregationRule.objects.filter(role_a_id="AUDITOR", role_b_id="GOVERNANCE_MANAGER")


def fix(apps, schema_editor):
    """The auditor × governance manager rule was seeded with the compliance manager's reason."""
    rule(apps).filter(reason=OLD).update(reason=NEW)


def restore(apps, schema_editor):
    rule(apps).filter(reason=NEW).update(reason=OLD)


class Migration(migrations.Migration):
    dependencies = [("core", "0016_notification_i18n")]

    operations = [migrations.RunPython(fix, restore)]
