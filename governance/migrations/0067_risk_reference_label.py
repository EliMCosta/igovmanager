import django.db.models.deletion
from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0066_text_labels"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="governanceriskassessment",
            name="risk",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="assessments",
                to="governance.governancerisk",
                verbose_name="Risk",
            ),
        ),
        migrations.AlterField(
            model_name="governanceriskcontrol",
            name="risk",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="control_links",
                to="governance.governancerisk",
                verbose_name="Risk",
            ),
        ),
        migrations.AlterField(
            model_name="riskinstitutionalorigin",
            name="risk",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="institutional_origins",
                to="governance.governancerisk",
                verbose_name="Risk",
            ),
        ),
        migrations.AlterField(
            model_name="risktreatmentaction",
            name="risk",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="treatment_actions",
                to="governance.governancerisk",
                verbose_name="Risk",
            ),
        ),
        migrations.AlterField(
            model_name="risktreatmentreferral",
            name="risk",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="referrals",
                to="governance.governancerisk",
                verbose_name="Risk",
            ),
        ),
        ensure_identity_triggers(),
    ]
