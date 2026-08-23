from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0008_release_legacy_audit_reviewers"),
    ]

    operations = [
        migrations.AddField(
            model_name="compliancefinding",
            name="remediation_summary",
            field=models.TextField(blank=True),
        ),
    ]
