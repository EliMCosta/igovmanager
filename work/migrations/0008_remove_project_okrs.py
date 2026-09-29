from django.db import migrations

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0003_database_protection"),
        ("work", "0007_project_risk_scoring"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.DeleteModel(name="KRContribution"),
        migrations.DeleteModel(name="OKRCheckIn"),
        migrations.DeleteModel(name="KeyResult"),
        migrations.DeleteModel(name="OKRObjective"),
        migrations.DeleteModel(name="OKRCycle"),
        migrations.RemoveField(model_name="project", name="okr_enabled"),
        ensure_identity_triggers(),
    ]
