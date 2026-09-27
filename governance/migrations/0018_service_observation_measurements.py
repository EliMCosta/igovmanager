from django.db import migrations, models
import django.db.models.deletion

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("governance", "0017_indicator_system_source")]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="serviceobservation",
            name="measurement",
            field=models.ForeignKey(
                to="governance.indicatormeasurement",
                on_delete=django.db.models.deletion.PROTECT,
                null=True,
                blank=True,
                editable=False,
                related_name="service_observations",
                related_query_name="serviceobservation",
            ),
        ),
        ensure_identity_triggers(),
    ]
