from django.db import migrations, models
from django.db.models import F

from core.database_protection import ensure_identity_triggers


def keep_diverging_authorities(apps, schema_editor):
    # A plan approved by another body than its cycle's final-draft body keeps it, as before; one
    # without any authority follows the cycle.
    Plan = apps.get_model("governance", "ICTPlan")
    alias = schema_editor.connection.alias
    Plan.objects.using(alias).filter(approval_body__isnull=False).exclude(
        approval_body_id=F("cycle__final_body_id")
    ).update(approval_body_customized=True)


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0072_release_stage_blocker_i18n"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="ictplan",
            name="approval_body_customized",
            field=models.BooleanField(
                default=False, editable=False, verbose_name="Approving authority set for this plan"
            ),
        ),
        migrations.RunPython(keep_diverging_authorities, migrations.RunPython.noop),
        ensure_identity_triggers(),
    ]
