from django.db import migrations, models

from core.database_protection import ensure_identity_triggers

# A plain ADD COLUMN: on SQLite, AddField of a NOT NULL column rebuilds the table, which breaks the semantic
# version trigger of governance_processmodelrevision that reads governance_processcycle.
ADD = "ALTER TABLE governance_processcycle ADD COLUMN light boolean NOT NULL DEFAULT false"
DROP = "ALTER TABLE governance_processcycle DROP COLUMN light"


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0102_bpms_project_instances"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(ADD, DROP)],
            state_operations=[
                migrations.AddField(
                    model_name="processcycle",
                    name="light",
                    field=models.BooleanField(default=False, editable=False, verbose_name="Simplified edit"),
                ),
            ],
        ),
        ensure_identity_triggers(),
    ]
