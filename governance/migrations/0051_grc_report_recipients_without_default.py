from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0050_apostille_without_end_date"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="grcreport",
            name="recipients",
            field=models.CharField(max_length=500, verbose_name="Addressees"),
        ),
        migrations.AlterField(
            model_name="grcreportprofile",
            name="recipients",
            field=models.CharField(max_length=500, verbose_name="Organizational addressees"),
        ),
        ensure_identity_triggers(),
    ]
