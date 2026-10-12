from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0071_improvement_verified_at_label"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="releasestage",
            name="blocker_i18n",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        ensure_identity_triggers(),
    ]
