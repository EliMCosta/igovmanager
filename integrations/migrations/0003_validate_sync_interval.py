import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("integrations", "0002_mapping_external_type")]

    operations = [
        migrations.AlterField(
            model_name="glpiconnection",
            name="sync_interval_minutes",
            field=models.PositiveSmallIntegerField(
                default=15,
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
        migrations.AddConstraint(
            model_name="glpiconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(("sync_interval_minutes__gte", 1)),
                name="glpi_sync_interval_positive",
            ),
        ),
    ]
