from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0074_referral_return_document_labels"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="deploymenttarget",
            name="environment",
            field=models.CharField(
                choices=[("TEST", "Staging"), ("PRODUCTION", "Production")],
                max_length=12,
                verbose_name="Environment",
            ),
        ),
        ensure_identity_triggers(),
    ]
