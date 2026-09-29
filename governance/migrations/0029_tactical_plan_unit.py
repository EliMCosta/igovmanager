import django.db.models.deletion
from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0009_notification_preferences"),
        ("governance", "0028_neutral_plan_kinds"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="ictplan",
            name="unit",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tactical_plans",
                to="core.organizationunit",
                verbose_name="Unit",
            ),
        ),
        migrations.AddConstraint(
            model_name="ictplan",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind", "TACTICAL"), ("unit__isnull", True), _connector="OR"),
                name="ict_plan_unit_only_tactical",
            ),
        ),
        ensure_identity_triggers(),
    ]
