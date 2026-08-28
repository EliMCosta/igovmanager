from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0010_program_campaign_closure"),
        ("core", "0009_guiding_documents_and_strategic_cascade"),
        ("governance", "0019_alter_planningmonitoringperiod_state"),
    ]

    operations = [
        migrations.RenameModel(
            old_name="NormativeInstrument",
            new_name="GuidingDocument",
        ),
        migrations.RenameModel(
            old_name="NormativeRevision",
            new_name="GuidingDocumentRevision",
        ),
        migrations.RenameModel(
            old_name="GovernanceObjective",
            new_name="ICTStrategicObjective",
        ),
        migrations.RenameModel(
            old_name="StrategicObjectiveVersion",
            new_name="ICTStrategicObjectiveVersion",
        ),
        migrations.RemoveConstraint(
            model_name="guidingdocumentrevision",
            name="uniq_normative_instrument_revision",
        ),
        migrations.RemoveConstraint(
            model_name="guidingdocumentrevision",
            name="uniq_normative_instrument_approved",
        ),
        migrations.RemoveConstraint(
            model_name="guidingdocumentrevision",
            name="uniq_normative_instrument_open",
        ),
        migrations.RenameField(
            model_name="guidingdocumentrevision",
            old_name="instrument",
            new_name="document",
        ),
        migrations.RenameField(
            model_name="planningneed",
            old_name="strategic_alignment",
            new_name="alignment_rationale",
        ),
    ]
