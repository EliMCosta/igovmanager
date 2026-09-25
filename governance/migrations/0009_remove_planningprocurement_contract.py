from django.db import migrations

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("governance", "0008_legacy_lots_and_acceptances")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.RemoveField(model_name="planningprocurement", name="contract"),
        ensure_identity_triggers(),
    ]
