from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0015_auditor_reads_audited_records"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="notification",
            name="i18n",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        ensure_identity_triggers(),
    ]
