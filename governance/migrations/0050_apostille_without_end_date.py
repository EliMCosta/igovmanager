from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


def clear_apostille_end_dates(apps, schema_editor):
    # The term never followed these dates; they only came from spreadsheet cells.
    apps.get_model("governance", "ContractInstrument").objects.filter(
        instrument_type="APOSTILLE", end_date__isnull=False
    ).update(end_date=None)


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0049_planning_it_labels"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.RunPython(clear_apostille_end_dates, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="contractinstrument",
            constraint=models.CheckConstraint(
                condition=models.Q(("instrument_type", "APOSTILLE"), _negated=True)
                | models.Q(("end_date__isnull", True)),
                name="apostille_without_end_date",
            ),
        ),
        ensure_identity_triggers(),
    ]
