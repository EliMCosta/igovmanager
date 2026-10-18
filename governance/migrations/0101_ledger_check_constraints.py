from django.db import migrations, models
from django.db.models import Q

from core.database_protection import drop_ledger_guards, ensure_identity_triggers

TYPES = ["COMMITMENT", "SETTLEMENT", "PAYMENT", "ADJUSTMENT", "REVERSAL"]
AMOUNT_SIGN = (Q(entry_type="ADJUSTMENT") & ~Q(amount=0)) | (~Q(entry_type="ADJUSTMENT") & Q(amount__gt=0))
YEAR_RANGE = Q(fiscal_year__gte=2000, fiscal_year__lte=2100)


def fix_years_or_stop(apps, schema_editor):
    """A year outside 2000-2100 (such as 0 from a blank cell) becomes the year of the entry's date, as a blank
    one does today; a reversal takes its original's. Other refused values cannot be guessed: stop and name them."""
    entries = apps.get_model("governance", "FinancialEntry")._base_manager
    for entry in entries.exclude(YEAR_RANGE).exclude(entry_type="REVERSAL"):
        if 2000 <= entry.occurred_on.year <= 2100:
            entries.filter(pk=entry.pk).update(fiscal_year=entry.occurred_on.year)
    for entry in entries.exclude(YEAR_RANGE).filter(entry_type="REVERSAL").select_related("reversal_of"):
        entries.filter(pk=entry.pk).update(fiscal_year=entry.reversal_of.fiscal_year)
    refused = list(
        entries.exclude(AMOUNT_SIGN & YEAR_RANGE & Q(entry_type__in=TYPES)).values_list("pk", flat=True)[:50]
    )
    if refused:
        raise RuntimeError(
            "These financial entries have a zero or negative amount (a non-zero adjustment may be negative), "
            "a fiscal year outside 2000-2100 that their date cannot replace, or an unknown type. Correct them "
            f"in the database, then migrate again: {', '.join(str(pk) for pk in refused)}"
        )


class Migration(migrations.Migration):
    dependencies = [("governance", "0100_source_text_verbose_names")]

    operations = [
        ensure_identity_triggers(reverse=True),
        # The guards refuse the year fix; the identity step at the end restores them.
        migrations.RunPython(drop_ledger_guards, migrations.RunPython.noop),
        migrations.RunPython(fix_years_or_stop, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="financialentry",
            constraint=models.CheckConstraint(condition=AMOUNT_SIGN, name="financial_entry_amount_sign"),
        ),
        migrations.AddConstraint(
            model_name="financialentry",
            constraint=models.CheckConstraint(condition=YEAR_RANGE, name="financial_entry_fiscal_year_range"),
        ),
        migrations.AddConstraint(
            model_name="financialentry",
            constraint=models.CheckConstraint(
                condition=Q(entry_type__in=TYPES), name="financial_entry_type_valid"
            ),
        ),
        ensure_identity_triggers(),
    ]
