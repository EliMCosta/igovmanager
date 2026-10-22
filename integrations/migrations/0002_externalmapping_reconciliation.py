from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("integrations", "0001_initial"), ("core", "0003_database_protection")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="externalmapping",
            name="reconciliation",
            field=models.JSONField(blank=True, default=dict, db_default={}, editable=False),
        ),
        ensure_identity_triggers(),
    ]
