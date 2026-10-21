"""Store control assessment states and conformity results as English codes.

Only the live columns are converted. Frozen records keep the old codes (the audit trail, submitted PDCA
period snapshots, recorded process events); compliance.models.LEGACY_* map them when read.
"""

from django.db import migrations, models

from core.database_protection import ensure_identity_triggers

STATES = {
    "RASCUNHO": "DRAFT",
    "EM_EXECUCAO": "IN_PROGRESS",
    "SUBMETIDA": "SUBMITTED",
    "DEVOLVIDA": "RETURNED",
    "APROVADA": "APPROVED",
    "REMOVIDA": "REMOVED",
}
RESULTS = {
    "CONFORME": "CONFORMS",
    "PARCIAL": "PARTIAL",
    "NAO_CONFORME": "NONCONFORMING",
    "NAO_APLICAVEL": "NOT_APPLICABLE",
}


def _convert(apps, states, results):
    assessments = apps.get_model("compliance", "ControlAssessment")._base_manager
    for old, new in states.items():
        assessments.filter(state=old).update(state=new)
    for old, new in results.items():
        assessments.filter(result=old).update(result=new)


def forward(apps, schema_editor):
    _convert(apps, STATES, RESULTS)


def backward(apps, schema_editor):
    _convert(apps, {new: old for old, new in STATES.items()}, {new: old for old, new in RESULTS.items()})


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0002_initial"),
        # ensure_identity_triggers installs every missing trigger: core 0003 must have created its own first.
        ("core", "0003_database_protection"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AlterField(
            model_name="controlassessment",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Draft"),
                    ("IN_PROGRESS", "Running"),
                    ("SUBMITTED", "Submitted"),
                    ("RETURNED", "Returned"),
                    ("APPROVED", "Approved"),
                    ("REMOVED", "Removed from campaign"),
                ],
                default="DRAFT",
                max_length=16,
                verbose_name="Status",
            ),
        ),
        migrations.AlterField(
            model_name="controlassessment",
            name="result",
            field=models.CharField(
                blank=True,
                choices=[
                    ("CONFORMS", "Compliant"),
                    ("PARTIAL", "Partially compliant"),
                    ("NONCONFORMING", "Not conforming"),
                    ("NOT_APPLICABLE", "Not applicable"),
                ],
                max_length=20,
                verbose_name="Result",
            ),
        ),
        migrations.RunPython(forward, backward),
        ensure_identity_triggers(),
    ]
