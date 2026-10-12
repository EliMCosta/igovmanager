import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0068_monitoring_kind_label"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="processdelivery",
            name="assignee",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="bpm_referrals",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Destination manager",
            ),
        ),
        migrations.AddField(
            model_name="processdelivery",
            name="title",
            field=models.CharField(blank=True, max_length=220, verbose_name="Initiative name"),
        ),
        ensure_identity_triggers(),
    ]
