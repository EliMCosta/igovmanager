from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("core", "0026_contract_acquisition_execution")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="notification",
            name="about",
            field=models.CharField(blank=True, db_index=True, default="", editable=False, max_length=100),
        ),
        migrations.AlterField(
            model_name="notification",
            name="severity",
            field=models.CharField(
                choices=[
                    ("INFO", "Information"),
                    ("ACTION", "Action required"),
                    ("WARNING", "Warning"),
                    ("CRITICAL", "Critical"),
                ],
                default="INFO",
                max_length=12,
                verbose_name="Severity",
            ),
        ),
        ensure_identity_triggers(),
    ]
