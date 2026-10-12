from django.db import migrations, models
from django.db.models import F

from core.database_protection import ensure_identity_triggers


def keep_chosen_authorities(apps, schema_editor):
    # A plan keeps another body than its cycle's final-draft body only if its authority page (or its
    # creation with a chosen authority) set it, which the audit trail records. A plan that differs
    # without such an event is stale, not chosen: it follows the cycle at the next sync.
    Plan = apps.get_model("governance", "ICTPlan")
    AuditEvent = apps.get_model("core", "AuditEvent")
    alias = schema_editor.connection.alias
    chosen = set(
        AuditEvent.objects.using(alias)
        .filter(
            action__in=["WORKFLOW_PLANNING_AUTHORITY", "WORKFLOW_TACTICAL_PLAN_CREATE"],
            object_type="governance.ictplan",
        )
        .values_list("object_id", flat=True)
    )
    diverging = (
        Plan.objects.using(alias)
        .filter(approval_body__isnull=False)
        .exclude(approval_body_id=F("cycle__final_body_id"))
    )
    ids = [pk for pk in diverging.values_list("pk", flat=True) if str(pk) in chosen]
    Plan.objects.using(alias).filter(pk__in=ids).update(approval_body_customized=True)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_initial"),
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
        migrations.RunPython(keep_chosen_authorities, migrations.RunPython.noop),
        ensure_identity_triggers(),
    ]
