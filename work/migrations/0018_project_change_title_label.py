from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("work", "0017_scheduling_mode_labels"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="projectchange",
            name="title",
            field=models.CharField(max_length=220, verbose_name="Title"),
        ),
        ensure_identity_triggers(),
    ]
