from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0069_process_delivery_assignee"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="publication",
            name="returned_payload",
            field=models.JSONField(blank=True, default=dict, verbose_name="Payload when returned"),
        ),
        ensure_identity_triggers(),
    ]
