from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("governance", "0006_supplier_optional_cnpj")]

    operations = [
        migrations.AlterField(
            model_name="topologynode",
            name="external_id",
            field=models.CharField(blank=True, max_length=220),
        ),
        migrations.AlterField(
            model_name="topologynode",
            name="external_source",
            field=models.CharField(blank=True, max_length=80),
        ),
    ]
