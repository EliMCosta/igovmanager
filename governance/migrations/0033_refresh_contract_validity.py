from datetime import date

from django.db import migrations


def refresh_contract_validity(apps, schema_editor):
    Contract = apps.get_model("governance", "Contract")
    database = schema_editor.connection.alias
    for contract in Contract.objects.using(database).prefetch_related("instruments").iterator(chunk_size=500):
        instruments = [
            item for item in contract.instruments.all()
            if item.end_date and item.instrument_type != "APOSTILLE"
        ]
        latest = max(
            instruments,
            key=lambda item: (
                item.instrument_type == "ADDENDUM",
                item.sequence,
                item.signed_at or item.start_date or date.min,
                item.created_at,
            ),
            default=None,
        )
        end_date = latest.end_date if latest else None
        if contract.current_end_date != end_date:
            Contract.objects.using(database).filter(pk=contract.pk).update(current_end_date=end_date)


class Migration(migrations.Migration):
    dependencies = [("governance", "0032_planningimprovementproposal")]
    operations = [migrations.RunPython(refresh_contract_validity, migrations.RunPython.noop)]
