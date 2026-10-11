from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0064_service_improvement_indicator"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="serviceimprovement",
            name="started_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True, verbose_name="Treatment started"
            ),
        ),
        migrations.AddField(
            model_name="serviceimprovement",
            name="action_taken",
            field=models.TextField(blank=True, editable=False, verbose_name="Action taken"),
        ),
        migrations.AddField(
            model_name="serviceimprovement",
            name="action_recorded_at",
            field=models.DateTimeField(blank=True, editable=False, null=True, verbose_name="Action recorded"),
        ),
        ensure_identity_triggers(),
    ]
