from uuid import NAMESPACE_URL, uuid5

from django.db import migrations

ACCEPTANCE_KEYS = uuid5(NAMESPACE_URL, "govtic:acquisition-acceptance")
LEGACY_REASON = "Recorded as receipt and acceptance before definitive acceptance was separated."


def create_lots(apps, schema_editor):
    """Each procurement that already named its contract becomes one awarded lot."""
    PlanningProcurement = apps.get_model("governance", "PlanningProcurement")
    ProcurementLot = apps.get_model("governance", "ProcurementLot")
    ProcurementLot.objects.bulk_create(
        ProcurementLot(
            procurement=procurement,
            number=1,
            title=procurement.title[:220],
            state="AWARDED",
            contract_id=procurement.contract_id,
        )
        # Skipping organized procurements keeps a rollback and reapply idempotent.
        for procurement in PlanningProcurement.objects.filter(
            contract__isnull=False, lots__isnull=True
        ).iterator()
    )


def restore_contracts(apps, schema_editor):
    """Rolling back keeps the lots and names the first awarded contract again."""
    PlanningProcurement = apps.get_model("governance", "PlanningProcurement")
    ProcurementLot = apps.get_model("governance", "ProcurementLot")
    for procurement in PlanningProcurement.objects.filter(contract__isnull=True).iterator():
        lot = (
            ProcurementLot.objects.filter(procurement=procurement, state="AWARDED").order_by("number").first()
        )
        if lot:
            PlanningProcurement.objects.filter(pk=procurement.pk).update(contract_id=lot.contract_id)


def accept_legacy_receipts(apps, schema_editor):
    """Existing receipts were recorded as receipt and acceptance at once."""
    Consumption = apps.get_model("governance", "AcquisitionConsumption")
    Acceptance = apps.get_model("governance", "AcquisitionAcceptance")
    Acceptance.objects.bulk_create(
        Acceptance(
            receipt=receipt,
            created_by_id=receipt.created_by_id,
            effective_on=receipt.effective_on,
            evidence=receipt.evidence,
            reason=LEGACY_REASON,
            request_key=uuid5(ACCEPTANCE_KEYS, str(receipt.pk)),
        )
        for receipt in Consumption.objects.filter(
            reversal_of__isnull=True, reversal__isnull=True, acceptance__isnull=True
        ).iterator()
    )


def remove_legacy_acceptances(apps, schema_editor):
    """Acceptances recorded after the migration are real decisions and stay."""
    apps.get_model("governance", "AcquisitionAcceptance").objects.filter(reason=LEGACY_REASON).delete()


class Migration(migrations.Migration):
    dependencies = [("governance", "0007_acquisition_lots_and_acceptance")]

    operations = [
        migrations.RunPython(create_lots, restore_contracts),
        migrations.RunPython(accept_legacy_receipts, remove_legacy_acceptances),
    ]
