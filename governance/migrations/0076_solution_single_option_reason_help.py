from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0075_deployment_target_staging_label"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="planningsolution",
            name="single_option_reason",
            field=models.TextField(
                blank=True,
                help_text="Required for a complete analysis with a single alternative.",
                verbose_name="Why other alternatives are not viable",
            ),
        ),
        ensure_identity_triggers(),
    ]
