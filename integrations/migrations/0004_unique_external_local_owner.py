from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("integrations", "0003_validate_sync_interval")]

    operations = [
        migrations.AddConstraint(
            model_name="externalmapping",
            constraint=models.UniqueConstraint(
                condition=models.Q(("local_id__isnull", False)),
                fields=("entity_type", "local_id"),
                name="uniq_external_local_owner",
            ),
        )
    ]
