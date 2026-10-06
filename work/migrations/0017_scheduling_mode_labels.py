from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("work", "0016_saved_task_filters"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="project",
            name="default_scheduling_mode",
            field=models.CharField(
                choices=[("MANUAL", "Manual"), ("AUTO", "Automatic")],
                default="AUTO",
                max_length=6,
                verbose_name="Default scheduling mode",
            ),
        ),
        migrations.AlterField(
            model_name="task",
            name="scheduling_mode",
            field=models.CharField(
                choices=[("MANUAL", "Manual"), ("AUTO", "Automatic")],
                default="MANUAL",
                max_length=6,
                verbose_name="Scheduling mode",
            ),
        ),
        ensure_identity_triggers(),
    ]
