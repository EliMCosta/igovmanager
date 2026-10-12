from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0067_risk_reference_label"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="contractperformancereview",
            name="kind",
            field=models.CharField(
                choices=[
                    ("PERIODIC", "Periodic"),
                    ("ONE_OFF", "One-off delivery"),
                    ("ON_DEMAND", "On demand"),
                ],
                default="PERIODIC",
                max_length=12,
                verbose_name="Monitoring type",
            ),
        ),
        ensure_identity_triggers(),
    ]
