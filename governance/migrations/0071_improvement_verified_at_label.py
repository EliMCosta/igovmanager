from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0070_publication_returned_payload"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="serviceimprovement",
            name="verified_at",
            field=models.DateTimeField(blank=True, editable=False, null=True, verbose_name="Verified at"),
        ),
        ensure_identity_triggers(),
    ]
