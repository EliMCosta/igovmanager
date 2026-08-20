from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("integrations", "0001_initial")]

    operations = [
        migrations.RemoveConstraint(
            model_name="externalmapping",
            name="uniq_external_mapping",
        ),
        migrations.AddField(
            model_name="externalmapping",
            name="external_type",
            field=models.CharField(
                default="Unknown",
                help_text="Itemtype/endpoint de origem no GLPI.",
                max_length=80,
            ),
            preserve_default=False,
        ),
        migrations.AddConstraint(
            model_name="externalmapping",
            constraint=models.UniqueConstraint(
                fields=("connection", "external_type", "external_id"),
                name="uniq_external_mapping",
            ),
        ),
        migrations.AlterModelOptions(
            name="externalmapping",
            options={"ordering": ["connection", "entity_type", "external_type", "external_id"]},
        ),
    ]
