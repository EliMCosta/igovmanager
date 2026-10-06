import compliance.models
from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0005_finding_related_controls"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="externalauditdiligenceartifact",
            name="direction",
            field=models.CharField(
                choices=[
                    ("RECEIVED", "Received with the request"),
                    ("RESPONSE", "Document or evidence of response"),
                    ("DELIVERY", "Proof of shipment"),
                ],
                max_length=12,
                verbose_name="Document type",
            ),
        ),
        migrations.AlterField(
            model_name="externalauditdiligenceartifact",
            name="file",
            field=models.FileField(
                blank=True,
                max_length=500,
                upload_to=compliance.models.diligence_artifact_upload_path,
                verbose_name="File",
            ),
        ),
        ensure_identity_triggers(),
    ]
