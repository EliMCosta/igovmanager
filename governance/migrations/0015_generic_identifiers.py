from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("governance", "0014_alter_changeassessment_external_reference")]
    operations = [
        migrations.RemoveConstraint(model_name="supplier", name="uniq_supplier_nonempty_cnpj"),
        migrations.RenameField(model_name="supplier", old_name="cnpj", new_name="tax_id"),
        migrations.AlterField(
            model_name="supplier", name="tax_id", field=models.CharField(max_length=64, blank=True)
        ),
        migrations.RenameField(model_name="contract", old_name="sei_url", new_name="document_url"),
        migrations.RenameField(model_name="contractinstrument", old_name="sei_url", new_name="document_url"),
    ]
