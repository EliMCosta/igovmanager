from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


def mark_installed(apps, schema_editor):
    """The processes ``builtin_processes`` already installed: their first cycle's start says so."""
    cycles = (
        apps.get_model("core", "AuditEvent")
        .objects.filter(action="WORKFLOW_BPM_STARTED", object_type="governance.processcycle")
        .filter(metadata__has_key="builtin")
        .values_list("object_id", flat=True)
    )
    processes = apps.get_model("governance", "ProcessCycle").objects.filter(pk__in=list(cycles))
    apps.get_model("governance", "ITProcess").objects.filter(
        pk__in=processes.values("process_id"), flow_type__gt=""
    ).update(builtin=True)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0030_budget_manager_indicator_read"),
        ("governance", "0106_process_contexts"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="itprocess",
            name="builtin",
            field=models.BooleanField(default=False, editable=False, verbose_name="Built-in"),
        ),
        ensure_identity_triggers(),
        migrations.RunPython(mark_installed, migrations.RunPython.noop),
    ]
