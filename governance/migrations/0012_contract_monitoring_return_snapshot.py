from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("governance", "0011_governancerisk_scf_risks_governancerisk_scf_threats")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="contractperformancereview",
            name="return_snapshot",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        ensure_identity_triggers(),
    ]
