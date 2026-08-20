from django.db import migrations, models

import governance.models


class Migration(migrations.Migration):
    dependencies = [("governance", "0005_protect_published_snapshots")]

    operations = [
        migrations.AlterField(
            model_name="supplier",
            name="cnpj",
            field=models.CharField(
                blank=True,
                max_length=14,
                validators=[governance.models.validate_cnpj],
            ),
        ),
        migrations.AddConstraint(
            model_name="supplier",
            constraint=models.UniqueConstraint(
                condition=~models.Q(cnpj=""),
                fields=("cnpj",),
                name="uniq_supplier_nonempty_cnpj",
            ),
        ),
    ]
