from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("governance", "0018_service_observation_measurements")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="contractassignment",
            name="act_reference",
            field=models.CharField(blank=True, max_length=80, verbose_name="Designation act"),
        ),
        migrations.AddField(
            model_name="contractassignment",
            name="starts_on",
            field=models.DateField(blank=True, null=True, verbose_name="Starts on"),
        ),
        migrations.AddField(
            model_name="contractassignment",
            name="ends_on",
            field=models.DateField(blank=True, null=True, verbose_name="Ends on"),
        ),
        ensure_identity_triggers(),
    ]
